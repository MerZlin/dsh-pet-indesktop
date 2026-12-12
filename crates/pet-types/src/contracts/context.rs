//! `context.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/context.schema.json (frozen by G1-10).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/context.schema.json",
        "G1-8 context projection, cache epoch, compaction cut, per-request usage",
        one_of(vec![
                    def_ref("cacheEpoch"),
                    def_ref("requestProjection"),
                    def_ref("prefixAssertion"),
                    def_ref("tokenEstimate"),
                    def_ref("usageRequest"),
                    def_ref("usageRollup"),
                    def_ref("b03Scope"),
                ])
                .describe("Discriminated union over the artifacts of the G1-8 contract (selected by `kind`): cache_epoch, request_projection, prefix_assertion, token_estimate, usage_request, usage_rollup, b03_scope. Semantics live in contracts/context.md; this file only pins the shapes that must be unrepresentable when wrong. It does not describe a product implementation and does not claim any of these records are produced today.")
        ,
        vec![
            ("namespacedId", string()
            .min_len(3)
            .max_len(256)
            .pattern("^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")),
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
            .describe("Same constraints as events.schema.json#/$defs/blobRef: a committed reference asserts the bytes landed and were fsynced. A usage row that names a provider object uses this rather than an inline object, so the unparsed vendor fields stay schema-checked by reference.")),
            ("timestamp", string()
            .min_len(20)
            .max_len(40)
            .format("date-time")),
            ("providerId", string()
            .pattern("^[a-z][a-z0-9-]{1,31}$")
            .describe("Provider adapter identity (openai-compat / anthropic / ...). Part of the cache epoch: a provider change is a new epoch.")),
            ("modelId", string()
            .min_len(1)
            .max_len(128)),
            ("tokenCount", integer()
            .min(0)),
            ("toolSchemaIdentity", object([
                ("toolSchemaId", def_ref("namespacedId")),
                ("digest", def_ref("digest")),
                ("toolNames", array_of(
                    string()
                    .min_len(1)
                    .max_len(64),
                )
                .min_items(0)),
            ])
            .required(["toolSchemaId", "digest", "toolNames"])
            .closed()
            .describe("Tool-schema identity of an epoch. digest = sha256 over the g1-cjson-v1 bytes of [{toolName, definitionDigest}, ...] in wire order, so the identity is recomputable from a projection's own toolSchemas array (rule E3).")),
            ("epochIdentity", object([
                ("contextRevision", integer()
                .min(0)
                .describe("The **stable** context revision of the (session, branch): it moves when the stable identity moves (a compaction, a fork, another model/provider/role/tool table, a replaced prefix) and never once per assembly. A build that bumps it on every request has made every request a new epoch, which is the defect rule E1 exists for.")),
                ("profileId", def_ref("namespacedId")
                .describe("The profile that asked. It is an epoch **input** and not only a table key: two profiles are two caches, and an epoch that merged them would let one profile's measurement describe the other.")),
                ("sessionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")),
                ("provider", def_ref("providerId")),
                ("model", def_ref("modelId")),
                ("roleId", string()
                .max_len(128)
                .describe("The role the work is done as (a fish-school role id). Empty = no configured role, which is a fact about the run and not a default role name.")),
                ("toolSchema", def_ref("toolSchemaIdentity")),
                ("connectionId", string()
                .max_len(128)
                .describe("The connection the request went out on (`conn:…`). A connection is one credential plus one endpoint, so it is the narrowest name for 'the same deployment answered'. Optional: a record written before the identity carried it, or a caller with no connection (a scripted provider, a bare assembler), states none, and an absent connection is not a claim about any endpoint. Empty is a fact about the record, never a default name. It is an epoch **input**: two connections of one adapter are two caches (review P2-1, endpoint-identity-gap).")),
                ("endpoint", string()
                .max_len(2048)
                .describe("The endpoint, normalized by the layer that resolved it: `scheme://host[:port]/path`, lowercased where the scheme says so, with a scheme's default port dropped and userinfo, query and fragment removed — so a credential written into a URL can never reach a record. Scheme, host, port and path are kept exactly because each of them selects a different cache at the provider. Optional for the same reason as connectionId.")),
                ("endpointDigest", def_ref("digest")
                .describe("sha256 over the same normalized endpoint **including its query**, in canonical (sorted) order. The query selects a cache domain (`?api-version=`) and can be a credential (`?key=`), so it enters the identity as a digest and never as text. Two spellings of one URL (parameter order, host case, an explicit default port) are one digest; any change of scheme, host, port, path or query is another. Optional for the same reason as connectionId.")),
            ])
            .required(["contextRevision", "profileId", "sessionId", "branchId", "provider", "model", "roleId", "toolSchema"])
            .closed()
            .describe("The inputs that define a cache epoch: who asked (profile, session, branch), what answers (provider, model, role), which deployment answered (connectionId, endpoint, endpointDigest) and what it may call (toolSchema). Any change among them opens a new epoch; no other field may open one. The stable bytes and the replaced-prefix generation are not identity fields — they are stated by `cacheEpoch.derivation` and `cacheEpoch.stableBytes`. The three deployment fields are optional only so that records written before they existed keep validating: a record that omits them states no deployment, which is different from stating an empty one.")),
            ("epochInvalidation", object([
                ("reason", enum_strs(&["compaction", "branch_fork", "model_switch", "provider_switch", "endpoint_switch", "role_switch", "tool_schema_change", "content_drift", "context_revision_bump", "finalization_downgrade", "unknown"])
                .typed(TypeName::String)
                .describe("One name per cause. Permission revision changes surface either as context_revision_bump (policy text changed) or as tool_schema_change (tool definitions changed). role_switch is the fish school's own cause: the same words under another role are another cache. endpoint_switch is the deployment's: the same adapter and model behind another connection or endpoint is another cache, and naming it provider_switch would send a reader looking for a protocol change that did not happen. content_drift is the one cause nobody chose — the records were rewritten, dropped or reordered under an unchanged identity — which is why its verdict is a violation and not a legal invalidation (rule S2).")),
                ("closedAt", def_ref("timestamp")),
                ("cacheLoss", object([
                    ("reason", enum_strs(&["compaction", "branch_fork", "model_switch", "provider_switch", "endpoint_switch", "role_switch", "tool_schema_change", "content_drift", "context_revision_bump", "finalization_downgrade", "unknown"])
                    .typed(TypeName::String)),
                    ("lostPrefixTokens", one_of(vec![def_ref("tokenCount"), null_type()])
                    .describe("The prefix the assembler was sending, in **estimated** tokens. Optional and nullable: a transition can be recorded without an estimate, and an estimate is never a measurement.")),
                    ("estimatorVersion", one_of(vec![string().min_len(1).max_len(64), null_type()])
                    .describe("Which estimator produced lostPrefixTokens, so a stored number can be re-derived rather than trusted.")),
                    ("actualLostTokens", one_of(vec![def_ref("tokenCount"), null_type()])
                    .describe("What the provider reported losing. null = it reported nothing, which cannot be derived from a local epoch change: never filled in from an estimate, never written as 0.")),
                    ("recorded", const_bool(true)),
                ])
                .required(["reason", "recorded"])
                .closed()
                .describe("Cross-epoch invalidation records the loss instead of failing the guard. recorded is a constant: an invalidation that is not recorded is a silent epoch change, which is exactly what rule E4 forbids.")),
            ])
            .required(["reason", "closedAt", "cacheLoss"])
            .closed()),
            ("cacheEpoch", object([
                ("kind", const_str("cache_epoch")),
                ("epochVersion", const_str("g1-epoch-v1")),
                ("epochId", def_ref("namespacedId")),
                ("profileId", def_ref("namespacedId")),
                ("identity", def_ref("epochIdentity")),
                ("derivation", object([
                    ("canonicalizationVersion", const_str("g1-cjson-v1")),
                    ("digest", def_ref("digest")
                    .describe("sha256 over the g1-cjson-v1 bytes of {identity, stableBytes}: the identity above plus the stable bytes this epoch was opened with. It is what `epochId` is taken from and what rule E2 recomputes.")),
                    ("stableBytesDigest", def_ref("digest")
                    .describe("sha256 over the stable bytes themselves (the system prompt, the durable summary and the replaced-prefix generation named in `stableBytes`), so the digest above can be checked without re-reading a prompt nobody kept.")),
                    ("idRule", enum_strs(&["sha256-first-16-hex", "sha256-first-32-hex"])
                    .typed(TypeName::String)
                    .describe("How many leading hex digits of `derivation.digest` the `epochId` carries. The length is the record writer's choice and must be stated, because two writers that took different lengths would emit different ids for one digest — and E2 could not tell that from a derivation bug.")),
                ])
                .required(["canonicalizationVersion", "digest", "stableBytesDigest", "idRule"])
                .closed()),
                ("stableBytes", object([
                    ("systemPromptDigest", def_ref("digest")),
                    ("summaryDigest", one_of(vec![
                        def_ref("digest"),
                        null_type(),
                    ])
                    .describe("The durable summary this epoch's prompt carries; `null` = no cut has been made in this (session, branch).")),
                    ("driftGeneration", integer()
                    .min(0)
                    .describe("How many times this conversation's prefix was **replaced** instead of extended. Zero for a healthy conversation: it moves only when rule S2 finds a broken prefix, and a build that moves it for anything else splits one domain into two for no reason.")),
                ])
                .required(["systemPromptDigest", "summaryDigest", "driftGeneration"])
                .closed()
                .describe("The stable bytes an epoch's id is derived from — as digests, not as text: the prompt belongs to the event log, and a record that copied it would be a second source for bytes that must be one.")),
                ("openedAt", def_ref("timestamp")),
                ("closedAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("invalidation", one_of(vec![
                    def_ref("epochInvalidation"),
                    null_type(),
                ])),
            ])
            .required(["kind", "epochVersion", "epochId", "profileId", "identity", "derivation", "stableBytes", "openedAt", "closedAt", "invalidation"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("closedAt", null_type()),
                    ])
                    .required(["closedAt"]),
                    properties_only([
                        ("invalidation", null_type()),
                    ]),
                ),
                when(
                    properties_only([
                        ("closedAt", string()),
                    ])
                    .required(["closedAt"]),
                    properties_only([
                        ("invalidation", def_ref("epochInvalidation")),
                    ]),
                ),
            ])
            .describe("One cache epoch record (authoritative table cache_epoch). Open epoch: closedAt=null and invalidation=null. Closed epoch: both set. epochId is derived, not chosen (rule E2), from the identity **and** the stable bytes. profileId is both an epoch input and the table key, so the key is (profileId, epochId) and two profiles can never share one cache domain.")),
            ("requestIdentity", object([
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
            .required(["profileId", "instanceId", "instanceEpoch", "backendId", "sessionId", "branchId", "turnId", "requestId"])
            .closed()
            .describe("Superset of the G1-1 identity: the same six required fields with the same wire types, plus turnId and requestId (a model request always has both). Field names and types must stay identical to identity.schema.json properties.identity.")),
            ("toolSchemaItem", object([
                ("toolName", string()
                .min_len(1)
                .max_len(64)),
                ("orderIndex", integer()
                .min(0)),
                ("definition", object_bare()),
                ("definitionDigest", def_ref("digest")),
            ])
            .required(["toolName", "orderIndex", "definition", "definitionDigest"])
            .closed()
            .describe("One tool definition exactly as sent to the provider. definitionDigest = sha256 over the g1-cjson-v1 bytes of definition. The definition lives in the projection because the projection IS the wire content; a digest over an unstated object would not be checkable.")),
            ("stablePrefix", object([
                ("encoding", const_str("utf-8")),
                ("systemPrompt", object([
                    ("text", string()
                    .min_len(1)),
                    ("digest", def_ref("digest")),
                ])
                .required(["text", "digest"])
                .closed()),
                ("toolSchemas", array_of(
                    def_ref("toolSchemaItem"),
                )
                .min_items(0)),
                ("stableFields", object_bare()
                .map_values(
                    string()
                    .max_len(2048),
                )),
                ("prefixDigest", def_ref("digest")),
            ])
            .required(["encoding", "systemPrompt", "toolSchemas", "stableFields", "prefixDigest"])
            .closed()
            .describe("The byte-stable head of the request. No volatile value may live here (rule P3): timestamps, request ids, nonces, progress and workspace state belong to dynamicTail. additionalProperties:false is what makes 'a new volatile field in the prefix' a structure error instead of a review comment.")),
            ("messageItem", object([
                ("index", integer()
                .min(0)),
                ("role", enum_strs(&["system", "user", "assistant", "tool"])
                .typed(TypeName::String)),
                ("contentRef", def_ref("namespacedId")),
                ("pairRole", enum_strs(&["none", "call", "result"])
                .typed(TypeName::String)),
                ("toolCallId", one_of(vec![
                    string()
                    .min_len(1)
                    .max_len(128),
                    null_type(),
                ])),
                ("messageDigest", def_ref("digest")),
            ])
            .required(["index", "role", "contentRef", "pairRole", "toolCallId", "messageDigest"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("pairRole", enum_strs(&["call", "result"])),
                    ])
                    .required(["pairRole"]),
                    properties_only([
                        ("toolCallId", string()
                        .min_len(1)
                        .max_len(128)),
                    ]),
                ),
                when(
                    properties_only([
                        ("pairRole", const_str("none")),
                    ])
                    .required(["pairRole"]),
                    properties_only([
                        ("toolCallId", null_type()),
                    ]),
                ),
            ])
            .describe("A message as a digest-bearing unit. messageDigest = sha256 over the g1-cjson-v1 bytes of {role, contentRef, toolCallId, pairRole}. Bodies stay in events/blobs; the projection only carries identity, which is all a structured prefix comparison needs.")),
            ("dynamicTailItem", object([
                ("kind", enum_strs(&["now", "task_progress", "workspace_state", "permission_state", "reminder", "attachment_fact"])
                .typed(TypeName::String)),
                ("position", const_str("after_messages")),
                ("text", string()
                .min_len(1)),
                ("digest", def_ref("digest")),
            ])
            .required(["kind", "position", "text", "digest"])
            .closed()
            .describe("A volatile fact injected at the end of the request, after the messages. It may change on every request inside one epoch without invalidating anything.")),
            ("cacheObservation", object([
                ("requested", boolean()),
                ("hitReportedByProvider", one_of(vec![
                    boolean(),
                    null_type(),
                ])),
                ("providerCacheKeyRef", one_of(vec![
                    string()
                    .min_len(1)
                    .max_len(256),
                    null_type(),
                ])),
            ])
            .required(["requested", "hitReportedByProvider", "providerCacheKeyRef"])
            .closed()
            .describe("What the provider said about caching. An observation, never a promise: a stable prefix does not guarantee a hit, a miss is not a contract violation, and a hit does not mean only the increment was transferred (rule L8 keeps the full input counted).")),
            ("requestProjection", object([
                ("kind", const_str("request_projection")),
                ("schemaVersion", const_str("g1-context-v1")),
                ("projectionId", def_ref("namespacedId")),
                ("identity", def_ref("requestIdentity")),
                ("epochId", def_ref("namespacedId")),
                ("epochIdentity", def_ref("epochIdentity")),
                ("prefix", def_ref("stablePrefix")),
                ("messages", array_of(
                    def_ref("messageItem"),
                )
                .min_items(0)),
                ("recordsComplete", boolean()
                .describe("Whether `prefix`/`messages` cover **everything this request sent**. True for a record this build writes: the list is the whole conversation the assembly still sends, not only the part old enough to be folded into the stable prefix. A record written before the list covered the request reads false — its records describe part of the prompt, so comparing them proves something about part of it, and the guard answers not_verified instead of reporting a partial comparison as a clean prefix (rule S5).")),
                ("injected", one_of(vec![
                    object([
                        ("tokens", def_ref("tokenCount")),
                        ("digest", def_ref("digest")),
                        ("blocks", integer()
                        .min(0)
                        .max(16)),
                    ])
                    .required(["tokens", "digest", "blocks"])
                    .closed(),
                    null_type(),
                ])
                .describe("The per-request state the caller appended after this prompt, which is **not** history: a finished child's result block, the coordinates of children still in flight. It has no durable id, it is rebuilt from live state on every round, and next round's copy sits after whatever the conversation grew by — so a wire-level comparison finds its common prefix ending where the previous request's block began, while the record list correctly extends. Stated beside the records so the two accounts cannot disagree silently; never compared, and never a reason to open an epoch. Absent = this request carried no such block.")),
                ("dynamicTail", array_of(
                    def_ref("dynamicTailItem"),
                )
                .min_items(0)),
                ("cache", def_ref("cacheObservation")),
                ("recordedAt", def_ref("timestamp")),
            ])
            .required(["kind", "schemaVersion", "projectionId", "identity", "epochId", "epochIdentity", "prefix", "messages", "dynamicTail", "cache", "recordedAt"])
            .closed()
            .describe("One model request as the provider sees it, described structurally: stable prefix + ordered messages + dynamic tail. This is what the prefix guard compares; it is not the durable event log (G1-2) and it carries no message bodies.")),
            ("prefixComparison", object([
                ("method", enum_strs(&["structured_message_prefix", "whole_json_starts_with"])
                .typed(TypeName::String)),
                ("bytesStartWithCheckUsed", const_bool(false)),
                ("referenceComplete", boolean()
                .describe("False when the previous projection is a truncated/partial capture. Such a basis cannot support a prefix claim (rule S5) even though its bytes may be a literal prefix.")),
                ("stableFieldsEqual", boolean()
            .describe("Whether the stable fields (system prompt, summary, identity) were equal. False with a replacement reason is the ordinary cross-epoch case; false with verdict=violation is a replaced prefix.")),
                ("toolSchemaOrderEqual", boolean()),
                ("messagePrefix", one_of(vec![
                    object([
                        ("isPrefix", boolean()),
                        ("comparedMessages", def_ref("tokenCount")),
                        ("firstDivergentIndex", one_of(vec![
                            integer()
                            .min(0),
                            null_type(),
                        ])),
                    ])
                    .required(["isPrefix", "comparedMessages", "firstDivergentIndex"])
                    .closed(),
                    null_type(),
                ])
                .describe("Required for a same_epoch assertion **that compared at least one record**, forbidden for a cross_epoch one (rule S4), and null when the reference carried no records at all (verdict not_verified): an isPrefix of true over zero records is a true statement about nothing, and it must not be readable as a verified prefix. comparedMessages is how many of the previous request's records were examined and found identical — for a rewritten pair, how far the two agreed before they diverged.")),
            ])
            .required(["method", "bytesStartWithCheckUsed", "referenceComplete", "stableFieldsEqual", "toolSchemaOrderEqual", "messagePrefix"])
            .closed()
            .describe("The comparison that produced a prefix assertion. bytesStartWithCheckUsed is a constant false: a guard that compares whole JSON text cannot express this record, so the forbidden method is unrepresentable rather than merely discouraged.")),
            ("prefixAssertion", object([
                ("kind", const_str("prefix_assertion")),
                ("assertionId", def_ref("namespacedId")),
                ("previousProjectionId", def_ref("namespacedId")),
                ("currentProjectionId", def_ref("namespacedId")),
                ("previousEpochId", def_ref("namespacedId")),
                ("currentEpochId", def_ref("namespacedId")),
                ("epochRelation", enum_strs(&["same_epoch", "cross_epoch"])
                .typed(TypeName::String)),
                ("verdict", enum_strs(&["ok", "violation", "legal_invalidation", "not_verified"])
                .typed(TypeName::String)
                .describe("The guard's answer for this pair. ok = the records were compared and every one of the previous request's is present, in order, with the same identity and payload digest. violation = the prefix was replaced (rule S2). legal_invalidation = a switch somebody made (rule E5). not_verified = **no record was compared** — the reference carried none, so every statement about it is a statement about the empty set; it is neither a pass nor a failure, and a reader that folds it into ok reads \"verified\" out of \"not looked at\". A writer must not report ok with comparedMessages = 0.")),
                ("comparison", def_ref("prefixComparison")),
                ("violations", array_of(
                    object([
                        ("ruleId", string()
                        .pattern("^[A-Z][A-Z0-9]*-?[0-9]{0,2}$")),
                        ("detail", string()
                        .min_len(1)
                        .max_len(512)),
                    ])
                    .required(["ruleId", "detail"])
                    .closed(),
                )
                .min_items(0)),
                ("cacheLoss", one_of(vec![
                    object([
                        ("reason", enum_strs(&["compaction", "branch_fork", "model_switch", "provider_switch", "endpoint_switch", "role_switch", "tool_schema_change", "content_drift", "context_revision_bump", "finalization_downgrade", "unknown"])
                        .typed(TypeName::String)),
                        ("lostPrefixTokens", one_of(vec![def_ref("tokenCount"), null_type()])
                        .describe("The prefix the assembler was sending, in **estimated** tokens. Optional and nullable: a transition can be recorded without an estimate, and an estimate is never a measurement.")),
                        ("estimatorVersion", one_of(vec![string().min_len(1).max_len(64), null_type()])
                        .describe("Which estimator produced lostPrefixTokens, so a stored number can be re-derived rather than trusted.")),
                        ("actualLostTokens", one_of(vec![def_ref("tokenCount"), null_type()])
                        .describe("What the provider reported losing. null = it reported nothing, which cannot be derived from a local epoch change: never filled in from an estimate, never written as 0.")),
                        ("recorded", const_bool(true)),
                    ])
                    .required(["reason", "recorded"])
                    .closed(),
                    null_type(),
                ])),
            ])
            .required(["kind", "assertionId", "previousProjectionId", "currentProjectionId", "previousEpochId", "currentEpochId", "epochRelation", "verdict", "comparison", "violations", "cacheLoss"])
            .closed()
            .describe("The guard's own record for an adjacent request pair, produced per request and not only in tests. Cross-epoch legal invalidation is a first-class verdict (legal_invalidation) with a recorded cache loss; it is never a failure. verdict=violation is the answer for a prefix that was **replaced** instead of extended — an edit, a removal or a reordering — and it never blocks the request: the request is sent, the epoch opens a new domain (derivation.stableBytes.driftGeneration moves), and this record says why. A violation whose epochRelation is cross_epoch is therefore normal for that one pair; the same-epoch case is kept for a baseline this build did not produce, and asserts the messages.")),
            ("tokenEstimate", object([
                ("kind", const_str("token_estimate")),
                ("estimateId", def_ref("namespacedId")),
                ("projectionId", def_ref("namespacedId")),
                ("estimatorVersion", const_str("g1-est-v1")),
                ("provider", def_ref("providerId")),
                ("model", def_ref("modelId")),
                ("baseline", object([
                    ("systemPromptTokens", def_ref("tokenCount")),
                    ("toolSchemaTokens", def_ref("tokenCount")),
                    ("protocolOverheadTokens", def_ref("tokenCount")),
                    ("totalTokens", def_ref("tokenCount")),
                ])
                .required(["systemPromptTokens", "toolSchemaTokens", "protocolOverheadTokens", "totalTokens"])
                .closed()
                .describe("Baseline for this provider+model only; it must not be reused across providers (rule T2).")),
                ("increments", array_of(
                    object([
                        ("source", enum_strs(&["message", "dynamic_tail"])
                        .typed(TypeName::String)
                        .describe("Where the increment comes from: a projection message or the dynamic tail. Tool results are messages with pairRole=result, so they are counted as source=message at their message index - there is a separate source only where there is a separate index space, and there is none here (rule T4).")),
                        ("index", def_ref("tokenCount")),
                        ("tokens", def_ref("tokenCount")),
                    ])
                    .required(["source", "index", "tokens"])
                    .closed(),
                )
                .min_items(0)),
                ("estimatedInputTokens", def_ref("tokenCount")),
                ("estimatedOutputTokens", one_of(vec![
                    def_ref("tokenCount"),
                    null_type(),
                ])),
                ("notUsage", const_bool(true)),
            ])
            .required(["kind", "estimateId", "projectionId", "estimatorVersion", "provider", "model", "baseline", "increments", "estimatedInputTokens", "estimatedOutputTokens", "notUsage"])
            .closed()
            .describe("A provider baseline plus per-unit increments. The two halves are separate on purpose: only a split estimate can be re-derived (rules T1, T1b, T4). notUsage is a constant so an estimate can never be mistaken for a usage record.")),
            ("usageMissing", object([
                ("reason", enum_strs(&["provider_did_not_report", "http_error_no_body", "cancelled_before_first_usage"])
                .typed(TypeName::String)),
                ("estimatesRef", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])),
            ])
            .required(["reason", "estimatesRef"])
            .closed()
            .describe("Explicit absence. An estimate may be referenced here as an aid; it never fills the token fields (rule L6).")),
            ("usageRequest", object([
                ("kind", const_str("usage_request")),
                ("usageId", def_ref("namespacedId")),
                ("identity", def_ref("requestIdentity")),
                ("epochId", def_ref("namespacedId")),
                ("attempt", integer()
                .min(1)),
                ("requestKind", enum_strs(&["planner", "answer", "compaction", "finalization"])
                .typed(TypeName::String)),
                ("usageSource", enum_strs(&["provider_reported", "provider_stream_final", "provider_missing"])
                .typed(TypeName::String)),
                ("accountingBasis", const_str("full_input")),
                ("inputTokens", def_ref("tokenCount")),
                ("cachedInputTokens", one_of(vec![
                    def_ref("tokenCount"),
                    null_type(),
                ])
                .describe("The part of inputTokens the provider reported as a cache hit; null when it reported no cache detail. Null is the honest value: a fabricated 0 reads as a measured miss and makes every hit rate wrong.")),
                ("cacheWriteTokens", one_of(vec![
                    def_ref("tokenCount"),
                    null_type(),
                ])),
                ("outputTokens", def_ref("tokenCount")),
                ("reasoningTokens", one_of(vec![
                    def_ref("tokenCount"),
                    null_type(),
                ])),
                ("providerRaw", one_of(vec![
                    def_ref("blobRef"),
                    null_type(),
                ])
                .describe("The provider's own usage object, verbatim, as an fsynced blob reference — the same reference the durable model_message carries, so a row exported from the ledger can still reach the vendor fields this build does not parse. Null or absent means the provider sent no object; it is not an empty one, and no field is inferred from it.")),
                ("totalTokens", def_ref("tokenCount")),
                ("missing", one_of(vec![
                    def_ref("usageMissing"),
                    null_type(),
                ])),
                ("recordedAt", def_ref("timestamp")),
            ])
            .required(["kind", "usageId", "identity", "epochId", "attempt", "requestKind", "usageSource", "accountingBasis", "inputTokens", "cachedInputTokens", "cacheWriteTokens", "outputTokens", "reasoningTokens", "totalTokens", "missing", "recordedAt"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("usageSource", const_str("provider_missing")),
                    ])
                    .required(["usageSource"]),
                    properties_only([
                        ("missing", def_ref("usageMissing")),
                    ]),
                ),
                when(
                    properties_only([
                        ("usageSource", enum_strs(&["provider_reported", "provider_stream_final"])),
                    ])
                    .required(["usageSource"]),
                    properties_only([
                        ("missing", null_type()),
                    ]),
                ),
            ])
            .describe("One authoritative per-request usage row (table usage_request). accountingBasis is a constant 'full_input': cached tokens are a subset of the input, so 'incremental_only' accounting is unrepresentable (rule L8). usageSource never includes an estimate (rule T3).")),
            ("usageRollup", object([
                ("kind", const_str("usage_rollup")),
                ("rollupId", def_ref("namespacedId")),
                ("profileId", def_ref("namespacedId")),
                ("scope", enum_strs(&["turn", "session", "branch"])
                .typed(TypeName::String)),
                ("scopeId", def_ref("namespacedId")),
                ("derivedFrom", array_of(
                    def_ref("namespacedId"),
                )
                .min_items(0)),
                ("attemptCount", def_ref("tokenCount")
                .describe("Number of usage_request rows (attempts) this rollup was computed from; must equal len(derivedFrom) (rule L7).")),
                ("requestCount", def_ref("tokenCount")
                .describe("Number of distinct logical requests among the derived rows (identity without attempt). A retried request counts once (rule L7).")),
                ("supersededAttemptIds", array_of(
                    def_ref("namespacedId"),
                )
                .min_items(0)
                .describe("usageIds of provider_missing rows whose logical request later got a provider-reported attempt. Those attempts are missing but not outstanding, so they never appear in missingRequestIds (rule L9).")),
                ("inputTokens", def_ref("tokenCount")),
                ("cachedInputTokens", one_of(vec![
                    def_ref("tokenCount"),
                    null_type(),
                ])
                .describe("Sum of the derived rows' cached input, or null when any row's value is null: a total of partly unknown figures is unknown, not zero.")),
                ("outputTokens", def_ref("tokenCount")),
                ("totalTokens", def_ref("tokenCount")),
                ("usageComplete", boolean()
                .describe("True iff missingRequestIds is empty, i.e. every logical request's last attempt reported usage. An unresolved attempt left behind by a successful retry does not make the figure incomplete (rule L9).")),
                ("missingRequestIds", array_of(
                    def_ref("namespacedId"),
                )
                .min_items(0)
                .describe("Logical requestIds (not usageIds) whose latest attempt is still provider_missing or has no row at all (rule L9).")),
                ("authoritative", const_bool(false)),
                ("rebuildable", const_bool(true)),
                ("rebuiltAt", def_ref("timestamp")),
            ])
            .required(["kind", "rollupId", "profileId", "scope", "scopeId", "derivedFrom", "attemptCount", "requestCount", "supersededAttemptIds", "inputTokens", "cachedInputTokens", "outputTokens", "totalTokens", "usageComplete", "missingRequestIds", "authoritative", "rebuildable", "rebuiltAt"])
            .closed()
            .describe("A turn/session aggregate that is a cache, not a fact: authoritative is a constant false and rebuildable a constant true. Every value must be reproducible from its derivedFrom rows (rules L5, L7, L9); a total without rows is not a ledger. Two ledgers live here: attemptCount counts usage_request rows (one per attempt), requestCount counts distinct logical requests (identity without attempt). Completeness is a logical-request question: a missing attempt that a later attempt of the same request superseded does not make the cumulative figure incomplete.")),
            ("b03Table", object([
                ("tableName", string()
                .pattern("^[a-z][a-z0-9_]{2,63}$")),
                ("recordKind", enum_strs(&["usage_request", "cache_epoch", "usage_rollup"])
                .typed(TypeName::String)),
                ("authoritative", boolean()),
                ("keyColumns", array_of(
                    string()
                    .min_len(1)
                    .max_len(64),
                )
                .min_items(1)),
                ("writtenBy", const_str("harness-service")),
                ("rebuildable", boolean()),
                ("purpose", string()
                .min_len(1)
                .max_len(512)),
            ])
            .required(["tableName", "recordKind", "authoritative", "keyColumns", "writtenBy", "rebuildable", "purpose"])
            .closed()),
            ("b03Excluded", object([
                ("itemId", enum_strs(&["projection_body", "provider_cache_hit_claim", "token_estimate", "turn_budget_counter"])
                .typed(TypeName::String)),
                ("owner", string()
                .min_len(1)
                .max_len(128)),
                ("reason", string()
                .min_len(1)
                .max_len(512)),
            ])
            .required(["itemId", "owner", "reason"])
            .closed()
            .describe("Things deliberately not in this ledger. The enum makes omission structural: a manifest that forgets token estimates cannot be written.")),
            ("b03Aggregate", object([
                ("id", string()
                .pattern("^[A-Z][A-Z0-9-]{0,15}$")),
                ("from", const_str("usage_request")),
                ("to", const_str("usage_rollup")),
                ("fields", array_of(
                    string()
                    .min_len(1)
                    .max_len(64),
                )
                .min_items(1)),
            ])
            .required(["id", "from", "to", "fields"])
            .closed()
            .describe("One aggregate mapping: which rollup fields are reproducible from which source rows. A numeric field absent from every mapping has no path back to a row.")),
            ("b03Scope", object([
                ("kind", const_str("b03_scope")),
                ("scopeVersion", const_str("g1-b03-v1")),
                ("tables", array_of(
                    def_ref("b03Table"),
                )
                .min_items(1)),
                ("excluded", array_of(
                    def_ref("b03Excluded"),
                )
                .min_items(1)),
                ("aggregates", array_of(
                    def_ref("b03Aggregate"),
                )
                .min_items(1)),
            ])
            .required(["kind", "scopeVersion", "tables", "excluded", "aggregates"])
            .closed()
            .describe("The B-03 answer: the table/record scope of the usage and cache-epoch ledger. Authoritative set is small and explicit; everything else is either a rebuildable cache or declared out of scope.")),
        ],
    )
}
