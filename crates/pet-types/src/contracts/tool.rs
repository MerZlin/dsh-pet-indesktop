//! `tool.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/tool.schema.json (frozen by G1-10).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/tool.schema.json",
        "G1-4 Tool, Permission and Desktop Capability Contract",
        def_ref("toolOperation")
                .describe("Single schema source for the tool domain: tool descriptor (registration-time declaration), dispatch record, outcome record, approval binding, execution-time recheck, prompt-interrupt record, plus the case shapes used by fixtures/permissions (permission evaluation, desktop capability exchange, plugin trust/revocation). Wire events keep their authoritative shapes in events.schema.json (payloadToolCall / payloadToolResult / payloadPermissionDecision); every dispatch and outcome produced under this schema is projected onto those event payload shapes and validated there, so the two schemas cannot drift silently. Path strings are normalized with rule version g1-pathnorm-v1 (see permission.md §5).")
        ,
        vec![
            ("namespacedId", string()
            .min_len(3)
            .max_len(256)
            .pattern("^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")),
            ("digest", string()
            .pattern("^sha256:[0-9a-f]{64}$")),
            ("timestamp", string()
            .format("date-time")),
            ("normalizedPath", not_(
                any_of(vec![
                    Node::default()
                    .pattern("\\\\"),
                    Node::default()
                    .pattern("(^|/)\\.\\.(/|$)"),
                ]),
            )
            .typed(TypeName::String)
            .min_len(1)
            .max_len(4096)
            .pattern("^(?:[A-Za-z]:/|//|/)")
            .and_not(
                any_of(vec![
                    Node::default()
                    .pattern("\\\\"),
                    Node::default()
                    .pattern("(^|/)\\.\\.(/|$)"),
                ]),
            )
            .describe("Absolute path after g1-pathnorm-v1: forward slashes only, no '..' segment, drive/UNC/root anchor required. Relative paths, unexpanded environment variables, and 8.3 short names are not representable.")),
            ("pathShape", not_(
                any_of(vec![
                    Node::default()
                    .pattern("\\\\"),
                    Node::default()
                    .pattern("(^|/)\\.\\.(/|$)"),
                ]),
            )
            .pattern("^(?:[A-Za-z]:/|//|/)")
            .describe("Shape constraint applied to a string that is claimed to be a normalized filesystem path (g1-pathnorm-v1): absolute anchor, forward slashes only, no '..' segment.")),
            ("pathPattern", not_(
                any_of(vec![
                    Node::default()
                    .pattern("\\\\"),
                    Node::default()
                    .pattern("(^|/)\\.\\.(/|$)"),
                ]),
            )
            .typed(TypeName::String)
            .min_len(1)
            .max_len(4096)
            .pattern("^(?:[A-Za-z]:/|//|/)")
            .and_not(
                any_of(vec![
                    Node::default()
                    .pattern("\\\\"),
                    Node::default()
                    .pattern("(^|/)\\.\\.(/|$)"),
                ]),
            )
            .describe("A normalized absolute path, optionally with '*' and '**' glob segments, used to declare a read or write set.")),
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
            .describe("Same constraints as events.schema.json#/$defs/blobRef. A committed reference asserts that the bytes landed and were fsynced; a truncated inline preview never stands in for the complete result.")),
            ("toolName", string()
            .min_len(1)
            .max_len(128)
            .pattern("^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")),
            ("effectClass", enum_strs(&["read", "write", "delete", "network", "execute", "desktop"])
            .typed(TypeName::String)),
            ("approvalRule", object([
                ("requirement", enum_strs(&["none", "on_hard_guard", "always"])
                .typed(TypeName::String)
                .describe("Tool-declared approval demand. 'none' only means the tool itself does not demand approval; a hard guard can still force ask or deny (permission.md P2).")),
                ("scope", enum_strs(&["once", "per_target_version", "session"])
                .typed(TypeName::String)
                .describe("How far an approval reaches. 'session' is still bounded by permission revision, tool implementation version and target version.")),
                ("expiresInMs", integer()
                .min(1)),
                ("boundToTargetVersion", boolean()),
                ("boundToPermissionRevision", boolean()),
                ("boundToToolImplementationVersion", boolean()),
            ])
            .required(["requirement", "scope", "expiresInMs", "boundToTargetVersion", "boundToPermissionRevision", "boundToToolImplementationVersion"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("requirement", const_str("none")),
                    ])
                    .required(["requirement"]),
                    properties_only([
                        ("scope", const_str("once")),
                    ]),
                ),
                when(
                    properties_only([
                        ("requirement", enum_strs(&["on_hard_guard", "always"])),
                    ])
                    .required(["requirement"]),
                    properties_only([
                        ("boundToTargetVersion", const_bool(true)),
                        ("boundToPermissionRevision", const_bool(true)),
                        ("boundToToolImplementationVersion", const_bool(true)),
                    ]),
                ),
            ])
            .describe("An approval that is not bound to target version + permission revision + tool implementation version cannot be enforced at the access point, so the binding flags are pinned true whenever approval is demanded at all.")),
            ("outputHandling", object([
                ("inlineLimitBytes", integer()
                .min(0)),
                ("spillTo", const_str("blob")),
                ("fullResultPersisted", const_bool(true)),
                ("truncationMarker", const_str("explicit_marker")),
            ])
            .required(["inlineLimitBytes", "spillTo", "fullResultPersisted", "truncationMarker"])
            .closed()
            .describe("Overflow goes to content-addressed blobs and the inline part carries an explicit truncation marker. A silent cut is not representable.")),
            ("retryPolicy", object([
                ("onUnknown", const_str("never")
                .describe("An operation whose side effect may have happened is never retried automatically; it goes to reconcile.")),
                ("onFailure", enum_strs(&["never", "bounded"])
                .typed(TypeName::String)),
            ])
            .required(["onUnknown", "onFailure"])
            .closed()),
            ("toolDescriptor", object([
                ("toolName", def_ref("toolName")),
                ("implementationVersion", string()
                .min_len(1)
                .max_len(128)),
                ("schemaDigest", def_ref("digest")
                .describe("Digest of the canonical argument schema. A change here is a context/cache epoch event (G1-8) and invalidates approvals bound to the old version.")),
                ("trustTier", enum_strs(&["T0", "T1", "T2", "T3"])
                .typed(TypeName::String)
                .describe("T0 trusted built-in, T1 petcore UI mod contribution, T2 restricted out-of-process host, T3 external agent/MCP. See permission.md §9.")),
                ("revocable", boolean()),
                ("revocationEpoch", integer()
                .min(1)
                .describe("Monotonic counter of the granting scope. A dispatch recorded with an epoch below the current one is refused with tool_snapshot_revoked.")),
                ("processBoundary", enum_strs(&["in_process", "supervised_child", "external_agent", "desktop_rpc"])
                .typed(TypeName::String)),
                ("effectClass", def_ref("effectClass")),
                ("sideEffectScope", enum_strs(&["none", "workspace", "profile", "system", "remote"])
                .typed(TypeName::String)),
                ("riskLevel", enum_strs(&["low", "medium", "high", "critical"])
                .typed(TypeName::String)),
                ("readSet", array_of(
                    def_ref("pathPattern"),
                )
                .describe("Declared read set. Empty is legal (e.g. a tool that only runs a command in the declared cwd scope).")),
                ("writeSet", array_of(
                    def_ref("pathPattern"),
                )
                .describe("Declared write set. Non-empty means the tool may mutate those paths, so the scheduler must hold an exclusive lease for them.")),
                ("declaredReadOnly", boolean()),
                ("declaredConcurrentSafe", boolean()),
                ("timeoutMs", integer()
                .min(1)),
                ("forceTermination", enum_strs(&["allowed", "forbidden"])
                .typed(TypeName::String)
                .describe("Whether the supervisor may kill the process tree when the deadline passes.")),
                ("maxOutputBytes", integer()
                .min(1)),
                ("interruptBehavior", enum_strs(&["cooperative", "force_kill_process_tree", "not_interruptible"])
                .typed(TypeName::String)
                .describe("cooperative: abortable at a safe point. force_kill_process_tree: the supervisor kills the tree. not_interruptible: cannot be stopped, so the result after an interrupt is outcome_unknown unless it is supervised out-of-process and observable.")),
                ("interruptGraceMs", integer()
                .min(0)),
                ("approvalRule", def_ref("approvalRule")),
                ("outputHandling", def_ref("outputHandling")),
                ("retryPolicy", def_ref("retryPolicy")),
                ("headlessBehavior", enum_strs(&["works", "unavailable", "requires_desktop_authorization"])
                .typed(TypeName::String)),
            ])
            .required(["toolName", "implementationVersion", "schemaDigest", "trustTier", "revocable", "revocationEpoch", "processBoundary", "effectClass", "sideEffectScope", "riskLevel", "readSet", "writeSet", "declaredReadOnly", "declaredConcurrentSafe", "timeoutMs", "forceTermination", "maxOutputBytes", "interruptBehavior", "interruptGraceMs", "approvalRule", "outputHandling", "retryPolicy", "headlessBehavior"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("effectClass", const_str("read")),
                    ])
                    .required(["effectClass"]),
                    properties_only([
                        ("writeSet", Node::default()
                        .max_items(0)),
                        ("declaredReadOnly", const_bool(true)),
                    ]),
                ),
                when(
                    properties_only([
                        ("effectClass", enum_strs(&["write", "delete"])),
                    ])
                    .required(["effectClass"]),
                    properties_only([
                        ("writeSet", Node::default()
                        .min_items(1)),
                        ("declaredReadOnly", const_bool(false)),
                    ]),
                ),
                when(
                    properties_only([
                        ("declaredConcurrentSafe", const_bool(true)),
                    ])
                    .required(["declaredConcurrentSafe"]),
                    properties_only([
                        ("writeSet", Node::default()
                        .max_items(0)),
                        ("declaredReadOnly", const_bool(true)),
                    ]),
                ),
                when(
                    properties_only([
                        ("sideEffectScope", const_str("system")),
                    ])
                    .required(["sideEffectScope"]),
                    properties_only([
                        ("forceTermination", const_str("allowed")),
                    ]),
                ),
                when(
                    properties_only([
                        ("effectClass", const_str("desktop")),
                    ])
                    .required(["effectClass"]),
                    properties_only([
                        ("headlessBehavior", enum_strs(&["unavailable", "requires_desktop_authorization"])),
                        ("processBoundary", const_str("desktop_rpc")),
                    ]),
                ),
                when(
                    properties_only([
                        ("trustTier", const_str("T0")),
                    ])
                    .required(["trustTier"]),
                    properties_only([
                        ("revocable", const_bool(false)),
                    ]),
                ),
                when(
                    properties_only([
                        ("trustTier", enum_strs(&["T1", "T2", "T3"])),
                    ])
                    .required(["trustTier"]),
                    properties_only([
                        ("revocable", const_bool(true)),
                    ]),
                ),
                when(
                    properties_only([
                        ("riskLevel", const_str("critical")),
                    ])
                    .required(["riskLevel"]),
                    properties_only([
                        ("approvalRule", properties_only([
                            ("requirement", const_str("always")),
                        ])),
                    ]),
                ),
            ])),
            ("targetIdentity", object([
                ("identityKind", enum_strs(&["file_id", "url", "process", "desktop_surface"])
                .typed(TypeName::String)),
                ("volumeSerial", string()
                .min_len(1)
                .max_len(64)),
                ("fileId", string()
                .min_len(1)
                .max_len(128)),
                ("resolvedChain", array_of(
                    enum_strs(&["none", "symlink", "junction", "reparse_point", "mount_point"])
                    .typed(TypeName::String),
                )
                .describe("Link kinds resolved on the way to the final object. A path normalizer alone cannot carry this: it is the observed object identity that is compared at the access point.")),
                ("url", string()
                .min_len(1)
                .max_len(4096)),
                ("urlOrigin", string()
                .min_len(1)
                .max_len(512)),
                ("processId", integer()
                .min(1)),
                ("processCreatedAt", def_ref("timestamp")),
            ])
            .required(["identityKind"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("identityKind", const_str("file_id")),
                    ])
                    .required(["identityKind"]),
                    requires(["volumeSerial", "fileId", "resolvedChain"]),
                ),
                when(
                    properties_only([
                        ("identityKind", const_str("process")),
                    ])
                    .required(["identityKind"]),
                    requires(["processId", "processCreatedAt"]),
                ),
            ])
            .describe("Object identity observed at the access point, not a re-stat of the path string: (volumeSerial, fileId) survives renames and does not survive replacement, which is exactly the TOCTOU signal.")),
            ("targetBinding", object([
                ("targetKind", enum_strs(&["file", "directory", "remote", "process", "desktop", "unknown"])
                .typed(TypeName::String)),
                ("normalizedTarget", string()
                .min_len(1)
                .max_len(4096)),
                ("versionState", enum_strs(&["present", "absent", "unknown"])
                .typed(TypeName::String)),
                ("targetVersion", one_of(vec![
                    def_ref("digest"),
                    null_type(),
                ])),
                ("targetIdentity", def_ref("targetIdentity")),
            ])
            .required(["targetKind", "normalizedTarget", "versionState"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("targetKind", enum_strs(&["file", "directory"])),
                    ])
                    .required(["targetKind"]),
                    properties_only([
                        ("normalizedTarget", def_ref("pathShape")),
                    ]),
                ),
                when(
                    properties_only([
                        ("versionState", const_str("present")),
                    ])
                    .required(["versionState"]),
                    properties_only([
                        ("targetVersion", def_ref("digest")),
                    ]),
                ),
                when(
                    properties_only([
                        ("versionState", enum_strs(&["absent", "unknown"])),
                    ])
                    .required(["versionState"]),
                    properties_only([
                        ("targetVersion", null_type()),
                    ]),
                ),
            ])),
            ("concurrencyLease", object([
                ("mode", enum_strs(&["exclusive", "shared_read"])
                .typed(TypeName::String)
                .describe("exclusive covers any tool with a non-empty write set or with declaredConcurrentSafe=false; shared_read may only run next to other shared_read leases.")),
                ("key", string()
                .min_len(1)
                .max_len(4096)),
                ("releaseCondition", const_str("execution_quiescent")
                .describe("Conflicting resources are released only after real quiescence, never when the UI merely shows an aborted turn.")),
                ("acquiredAt", def_ref("timestamp")),
                ("releasedAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("blockedByOperationId", def_ref("namespacedId")),
            ])
            .required(["mode", "key", "releaseCondition", "acquiredAt"])
            .closed()),
            ("toolDispatch", object([
                ("operationId", def_ref("namespacedId")),
                ("toolName", def_ref("toolName")),
                ("toolImplementationVersion", string()
                .min_len(1)
                .max_len(128)),
                ("argumentsDigest", def_ref("digest")),
                ("argumentsRef", def_ref("blobRef")),
                ("effectClass", def_ref("effectClass")),
                ("declaredReadOnly", boolean()),
                ("declaredConcurrentSafe", boolean()),
                ("timeoutMs", integer()
                .min(1)),
                ("maxOutputBytes", integer()
                .min(1)),
                ("riskLevel", enum_strs(&["low", "medium", "high", "critical"])
                .typed(TypeName::String)),
                ("trustTier", enum_strs(&["T0", "T1", "T2", "T3"])
                .typed(TypeName::String)),
                ("revocationEpoch", integer()
                .min(1)),
                ("permissionRevision", integer()
                .min(0)),
                ("target", def_ref("targetBinding")),
                ("concurrency", def_ref("concurrencyLease")),
                ("dispatchedAt", def_ref("timestamp")),
                ("deadlineAt", def_ref("timestamp")),
                ("shellDialect", object([
                    ("dialect", enum_strs(&["powershell", "cmd", "bash", "not_applicable"])
                    .typed(TypeName::String)),
                    ("parseStatus", enum_strs(&["parsed", "unparsable", "not_applicable"])
                    .typed(TypeName::String)
                    .describe("unparsable means the command cannot be statically decomposed; it is escalated to approval or denied, never silently executed as an opaque blob.")),
                    ("segmentCount", integer()
                    .min(0)),
                    ("resolvedExecutable", def_ref("normalizedPath")
                    .describe("Absolute path hit for the spawned program. Windows forbids spawning a bare command name.")),
                    ("opaqueConstructs", array_of(
                        string()
                        .min_len(1)
                        .max_len(64),
                    )),
                ])
                .required(["dialect", "parseStatus", "segmentCount"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("parseStatus", const_str("parsed")),
                        ])
                        .required(["parseStatus"]),
                        requires(["resolvedExecutable"]),
                    ),
                    when(
                        properties_only([
                            ("parseStatus", const_str("unparsable")),
                        ])
                        .required(["parseStatus"]),
                        properties_only([
                            ("opaqueConstructs", Node::default()
                            .min_items(1)),
                        ])
                        .required(["opaqueConstructs"]),
                    ),
                ])),
            ])
            .required(["operationId", "toolName", "toolImplementationVersion", "argumentsDigest", "effectClass", "declaredReadOnly", "declaredConcurrentSafe", "timeoutMs", "maxOutputBytes", "riskLevel", "trustTier", "revocationEpoch", "permissionRevision", "target", "concurrency", "dispatchedAt", "deadlineAt"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("effectClass", enum_strs(&["write", "delete"])),
                    ])
                    .required(["effectClass"]),
                    properties_only([
                        ("target", requires(["versionState"])),
                        ("concurrency", properties_only([
                            ("mode", const_str("exclusive")),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("declaredConcurrentSafe", const_bool(false)),
                    ])
                    .required(["declaredConcurrentSafe"]),
                    properties_only([
                        ("concurrency", properties_only([
                            ("mode", const_str("exclusive")),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("effectClass", const_str("execute")),
                    ])
                    .required(["effectClass"]),
                    requires(["shellDialect"]),
                ),
            ])),
            ("toolOutcome", object([
                ("operationId", def_ref("namespacedId")),
                ("outcome", enum_strs(&["not_started", "succeeded", "failed", "cancelled_quiescent", "outcome_unknown"])
                .typed(TypeName::String)
                .describe("Identical to events.schema.json payloadToolResult.outcome. outcome_unknown means the side effect may or may not have happened: it is never silently retried and never reported as not executed.")),
                ("pairState", enum_strs(&["paired", "unpaired_synthetic", "audit_only"])
                .typed(TypeName::String)),
                ("turnEffect", enum_strs(&["paired_result", "audit_only_no_turn_advance"])
                .typed(TypeName::String)
                .describe("A late or unknown result enters audit/reconcile and never advances an already-terminal turn nor fabricates a second paired result.")),
                ("executionQuiescent", boolean()
                .describe("Orthogonal to outcome: true only when execution is attested stopped. outcome_unknown does not imply false - a process may have exited (quiescent=true) while the effect it left behind cannot be classified. Conservative reading: false means 'not attested stopped', so conflicting resources stay held.")),
                ("quiescentAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("sideEffectStarted", boolean()),
                ("truncated", boolean()),
                ("totalBytesObserved", integer()
                .min(0)),
                ("inlineLimitBytes", integer()
                .min(0)),
                ("fullResult", object([
                    ("kind", enum_strs(&["blob", "artifact", "event", "none"])
                    .typed(TypeName::String)),
                    ("ref", one_of(vec![
                        string()
                        .min_len(1)
                        .max_len(512),
                        null_type(),
                    ])),
                ])
                .required(["kind", "ref"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("kind", const_str("none")),
                        ])
                        .required(["kind"]),
                        properties_only([
                            ("ref", null_type()),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("kind", enum_strs(&["blob", "artifact", "event"])),
                        ])
                        .required(["kind"]),
                        properties_only([
                            ("ref", string()
                            .min_len(1)),
                        ]),
                    ),
                ])),
                ("outputRef", def_ref("blobRef")),
                ("outputDigest", def_ref("digest")),
                ("summary", string()
                .max_len(4096)),
                ("exitCode", integer()),
                ("errorClass", enum_strs(&["timeout", "cancelled", "permission_denied", "not_found", "invalid_input", "resource_exhausted", "external_error", "internal_error", "unknown"])
                .typed(TypeName::String)),
                ("lateNotice", boolean()),
                ("auditRef", string()
                .min_len(1)
                .max_len(512)),
                ("reconcilePending", boolean()),
                ("recordedAt", def_ref("timestamp")),
            ])
            .required(["operationId", "outcome", "pairState", "turnEffect", "executionQuiescent", "sideEffectStarted", "truncated", "totalBytesObserved", "fullResult", "recordedAt"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("outcome", const_str("not_started")),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("sideEffectStarted", const_bool(false)),
                        ("executionQuiescent", const_bool(true)),
                    ]),
                ),
                when(
                    properties_only([
                        ("outcome", const_str("cancelled_quiescent")),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("executionQuiescent", const_bool(true)),
                    ]),
                ),
                when(
                    properties_only([
                        ("outcome", enum_strs(&["succeeded", "failed"])),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("executionQuiescent", const_bool(true)),
                    ]),
                ),
                when(
                    properties_only([
                        ("outcome", const_str("outcome_unknown")),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("reconcilePending", const_bool(true)),
                        ("pairState", const_str("audit_only")),
                        ("turnEffect", const_str("audit_only_no_turn_advance")),
                    ])
                    .required(["reconcilePending"]),
                ),
                when(
                    properties_only([
                        ("executionQuiescent", const_bool(false)),
                    ])
                    .required(["executionQuiescent"]),
                    properties_only([
                        ("quiescentAt", null_type()),
                    ]),
                ),
                when(
                    properties_only([
                        ("truncated", const_bool(true)),
                    ])
                    .required(["truncated"]),
                    properties_only([
                        ("fullResult", properties_only([
                            ("kind", enum_strs(&["blob", "artifact", "event"])),
                        ])),
                    ])
                    .required(["outputRef", "fullResult"]),
                ),
                when(
                    properties_only([
                        ("pairState", const_str("audit_only")),
                    ])
                    .required(["pairState"]),
                    properties_only([
                        ("turnEffect", const_str("audit_only_no_turn_advance")),
                    ])
                    .required(["auditRef"]),
                ),
                when(
                    properties_only([
                        ("pairState", enum_strs(&["paired", "unpaired_synthetic"])),
                    ])
                    .required(["pairState"]),
                    properties_only([
                        ("turnEffect", const_str("paired_result")),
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
                when(
                    properties_only([
                        ("executionQuiescent", const_bool(true)),
                    ])
                    .required(["executionQuiescent"]),
                    requires(["quiescentAt"]),
                ),
            ])),
            ("approvalBinding", object([
                ("approvalId", def_ref("namespacedId")),
                ("requestId", def_ref("namespacedId")),
                ("responseKind", enum_strs(&["approved", "denied", "expired", "cancelled"])
                .typed(TypeName::String)),
                ("respondedBy", enum_strs(&["user", "system_timeout", "policy"])
                .typed(TypeName::String)),
                ("respondedAt", def_ref("timestamp")),
                ("expiresAt", def_ref("timestamp")
                .describe("Half-open validity interval: an approval is usable only while respondedAt < expiresAt. respondedAt == expiresAt is already expired (permission.md P23), so a response landing exactly on the boundary must be recorded as responseKind=expired.")),
                ("permissionRevision", integer()
                .min(0)),
                ("approvalScope", string()
                .min_len(1)
                .max_len(512)),
                ("boundTarget", def_ref("targetBinding")),
                ("boundArgumentsDigest", def_ref("digest")),
                ("boundToolImplementationVersion", string()
                .min_len(1)
                .max_len(128)),
                ("boundOperationId", def_ref("namespacedId")),
                ("modelSuppliedApprovalIgnored", const_bool(true)
                .describe("An approved=true style argument coming from the model is never authorization; the field exists so a decision record can state that it was seen and ignored.")),
            ])
            .required(["approvalId", "requestId", "responseKind", "respondedBy", "respondedAt", "expiresAt", "permissionRevision", "approvalScope", "boundTarget", "boundArgumentsDigest", "boundToolImplementationVersion", "modelSuppliedApprovalIgnored"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("responseKind", const_str("approved")),
                    ])
                    .required(["responseKind"]),
                    properties_only([
                        ("respondedBy", const_str("user")),
                    ]),
                ),
                when(
                    properties_only([
                        ("responseKind", const_str("expired")),
                    ])
                    .required(["responseKind"]),
                    properties_only([
                        ("respondedBy", enum_strs(&["system_timeout", "policy"])),
                    ]),
                ),
            ])),
            ("executionRecheck", object([
                ("recheckedAt", def_ref("timestamp")),
                ("match", enum_strs(&["matched", "mismatch"])
                .typed(TypeName::String)),
                ("mismatchClass", enum_strs(&["path_replaced", "link_introduced", "content_changed", "target_created", "target_removed", "revision_changed", "tool_version_changed", "argument_digest_changed", "approval_expired"])
                .typed(TypeName::String)),
                ("verdict", enum_strs(&["proceed", "deny"])
                .typed(TypeName::String)),
                ("observedTarget", def_ref("targetBinding")),
                ("observedToolImplementationVersion", string()
                .min_len(1)
                .max_len(128)),
                ("observedPermissionRevision", integer()
                .min(0)),
                ("accessMethod", enum_strs(&["open_handle_then_verify_id", "single_use_token", "remote_idempotency_key", "not_applicable"])
                .typed(TypeName::String)),
            ])
            .required(["recheckedAt", "match", "verdict", "observedTarget", "observedToolImplementationVersion", "observedPermissionRevision", "accessMethod"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("match", const_str("mismatch")),
                    ])
                    .required(["match"]),
                    properties_only([
                        ("verdict", const_str("deny")),
                    ])
                    .required(["mismatchClass"]),
                ),
                when(
                    properties_only([
                        ("match", const_str("matched")),
                    ])
                    .required(["match"]),
                    properties_only([
                        ("verdict", const_str("proceed")),
                    ]),
                ),
            ])
            .describe("Second decision taken at the access point after approval. Comparing the approval-time target string with a fresh stat of the same string is not a recheck: the object must be identified through a handle (volumeSerial, fileId) or an equivalent single-use token and compared field by field.")),
            ("interruptRecord", object([
                ("interruptKind", enum_strs(&["user_cancel", "parent_cancel", "owner_destroy", "timeout", "budget_exhausted"])
                .typed(TypeName::String)),
                ("requestedAt", def_ref("timestamp")),
                ("ackAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("behaviorApplied", enum_strs(&["cooperative", "force_kill_process_tree", "not_interruptible"])
                .typed(TypeName::String)),
                ("processTreeKilled", boolean()),
                ("executionQuiescent", boolean()),
                ("quiescentAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("outcomeUncertain", boolean()),
                ("finalizationModelCalls", const_int(0)
                .describe("A user cancellation closes the turn deterministically: it never triggers a new model finalization call. A non-zero value here is a contract violation, not a timing difference.")),
                ("partialResultsListed", array_of(
                    string()
                    .min_len(1)
                    .max_len(512),
                )),
            ])
            .required(["interruptKind", "requestedAt", "ackAt", "behaviorApplied", "finalizationModelCalls", "executionQuiescent"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("behaviorApplied", const_str("force_kill_process_tree")),
                    ])
                    .required(["behaviorApplied"]),
                    requires(["processTreeKilled"]),
                ),
                when(
                    properties_only([
                        ("ackAt", null_type()),
                    ])
                    .required(["ackAt"]),
                    properties_only([
                        ("executionQuiescent", const_bool(false)),
                    ]),
                ),
            ])),
            ("toolOperation", object([
                ("toolContractVersion", const_str("g1-tools-v1")),
                ("descriptor", def_ref("toolDescriptor")),
                ("dispatch", def_ref("toolDispatch")),
                ("approval", def_ref("approvalBinding")),
                ("executionRecheck", def_ref("executionRecheck")),
                ("outcome", def_ref("toolOutcome")),
                ("interrupt", def_ref("interruptRecord")),
            ])
            .required(["toolContractVersion", "descriptor", "dispatch"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("approval", properties_only([
                            ("responseKind", const_str("approved")),
                        ])),
                    ])
                    .required(["approval"]),
                    requires(["executionRecheck"]),
                ),
                when(
                    properties_only([
                        ("descriptor", properties_only([
                            ("approvalRule", properties_only([
                                ("requirement", const_str("always")),
                            ])),
                        ])),
                        ("outcome", properties_only([
                            ("sideEffectStarted", const_bool(true)),
                        ])),
                    ])
                    .required(["descriptor", "outcome"]),
                    properties_only([
                        ("approval", properties_only([
                            ("responseKind", const_str("approved")),
                        ])),
                        ("executionRecheck", properties_only([
                            ("verdict", const_str("proceed")),
                        ])),
                    ])
                    .required(["approval", "executionRecheck"]),
                ),
                when(
                    properties_only([
                        ("executionRecheck", properties_only([
                            ("verdict", const_str("deny")),
                        ])),
                    ])
                    .required(["executionRecheck"]),
                    properties_only([
                        ("outcome", properties_only([
                            ("outcome", const_str("not_started")),
                            ("sideEffectStarted", const_bool(false)),
                            ("executionQuiescent", const_bool(true)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("approval", properties_only([
                            ("responseKind", enum_strs(&["denied", "expired", "cancelled"])),
                        ])),
                    ])
                    .required(["approval"]),
                    properties_only([
                        ("outcome", properties_only([
                            ("outcome", const_str("not_started")),
                            ("sideEffectStarted", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("outcome", properties_only([
                            ("executionQuiescent", const_bool(false)),
                        ])),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("dispatch", properties_only([
                            ("concurrency", properties_only([
                                ("releasedAt", null_type()),
                            ])),
                        ])),
                    ]),
                ),
            ])
            .describe("One tool operation. The approval -> recheck -> outcome chain is not optional once an approval is demanded (permission.md P50): an approved decision must be followed by an execution-point recheck, and a denied or mismatched recheck can never be followed by a started or successful side effect.")),
            ("permissionTarget", object([
                ("targetKind", enum_strs(&["file", "directory", "remote", "process", "desktop", "unknown"])
                .typed(TypeName::String)),
                ("normalizedTarget", string()
                .min_len(1)
                .max_len(4096)),
                ("sensitivity", enum_strs(&["none", "sensitive", "critical"])
                .typed(TypeName::String)
                .describe("critical = hard guard that no mode can turn into allow (credential stores, security gates, verifier). sensitive = hard guard that forces ask (system paths, startup entries, .git internals, browser profiles).")),
                ("insideWorkspace", boolean()),
                ("versionState", enum_strs(&["present", "absent", "unknown"])
                .typed(TypeName::String)),
            ])
            .required(["targetKind", "normalizedTarget", "sensitivity"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("targetKind", enum_strs(&["file", "directory"])),
                    ])
                    .required(["targetKind"]),
                    properties_only([
                        ("normalizedTarget", def_ref("pathShape")),
                    ]),
                ),
            ])),
            ("permissionCase", object([
                ("caseId", string()
                .min_len(1)
                .max_len(128)),
                ("mode", enum_strs(&["default", "auto", "yolo", "session_grant", "user_allow", "user_deny", "noninteractive", "plugin_suggestion", "parent_narrowed"])
                .typed(TypeName::String)),
                ("interactive", boolean()),
                ("uiAvailable", boolean()),
                ("hardGuard", object([
                    ("evaluated", const_bool(true)),
                    ("verdict", enum_strs(&["allow", "ask", "deny"])
                    .typed(TypeName::String)),
                    ("ruleIds", array_of(
                        string()
                        .pattern("^HG-[A-Z0-9-]+$"),
                    )),
                ])
                .required(["evaluated", "verdict", "ruleIds"])
                .closed()
                .describe("Layer A. Always computed first and always present in the record, including when the final answer is allow.")),
                ("convenience", object([
                    ("verdict", enum_strs(&["allow", "ask", "deny", "none"])
                    .typed(TypeName::String)),
                    ("source", enum_strs(&["policy_config", "session_grant", "user_approval", "mode_auto", "mode_yolo", "noninteractive", "plugin_suggestion", "parent_scope"])
                    .typed(TypeName::String)),
                ])
                .required(["verdict", "source"])
                .closed()
                .describe("Layer B. 'none' means no configurable rule spoke, so the layered default applies.")),
                ("contributors", array_of(
                    object([
                        ("verdict", enum_strs(&["allow", "ask", "deny"])
                        .typed(TypeName::String)),
                        ("source", enum_strs(&["policy_config", "session_grant", "user_approval", "mode_auto", "mode_yolo", "noninteractive", "plugin_suggestion", "parent_scope"])
                        .typed(TypeName::String)),
                    ])
                    .required(["verdict", "source"])
                    .closed(),
                )
                .min_items(1)
                .describe("Raw layer-B contributors in the order they were evaluated. The effective layer-B verdict is the deny-dominant join of these entries, never the first one that is not 'none' (permission.md P6). When present, the join must equal `convenience`.")),
                ("target", def_ref("permissionTarget")),
                ("expected", object([
                    ("finalDecision", enum_strs(&["allow", "ask", "deny"])
                    .typed(TypeName::String)),
                    ("decisionReason", enum_strs(&["hard_guard_deny", "hard_guard_ask", "config_allow", "config_ask", "session_grant", "user_approval", "noninteractive_default_deny", "plugin_suggestion_rejected", "parent_scope_narrowed", "no_ui_fail_closed"])
                    .typed(TypeName::String)),
                    ("ruleSource", enum_strs(&["hard_guard", "policy_config", "session_grant", "user_approval", "mode_auto", "mode_yolo", "noninteractive", "plugin_suggestion", "parent_scope"])
                    .typed(TypeName::String)),
                    ("hardGuardNotShortCircuited", boolean()),
                    ("approvalRequired", boolean()),
                ])
                .required(["finalDecision", "decisionReason", "ruleSource", "hardGuardNotShortCircuited", "approvalRequired"])
                .closed()),
            ])
            .required(["caseId", "mode", "interactive", "uiAvailable", "hardGuard", "convenience", "target", "expected"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("hardGuard", properties_only([
                            ("verdict", const_str("deny")),
                        ])),
                    ])
                    .required(["hardGuard"]),
                    properties_only([
                        ("expected", properties_only([
                            ("finalDecision", const_str("deny")),
                            ("decisionReason", const_str("hard_guard_deny")),
                            ("ruleSource", const_str("hard_guard")),
                            ("hardGuardNotShortCircuited", const_bool(true)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("uiAvailable", const_bool(false)),
                    ])
                    .required(["uiAvailable"]),
                    properties_only([
                        ("expected", properties_only([
                            ("finalDecision", enum_strs(&["deny", "allow"])),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("mode", const_str("noninteractive")),
                    ])
                    .required(["mode"]),
                    properties_only([
                        ("interactive", const_bool(false)),
                    ]),
                ),
                when(
                    properties_only([
                        ("contributors", Node::default()
                        .contains(
                            properties_only([
                                ("verdict", const_str("deny")),
                            ])
                            .required(["verdict"]),
                        )),
                    ])
                    .required(["contributors"]),
                    properties_only([
                        ("convenience", properties_only([
                            ("verdict", const_str("deny")),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("contributors", Node::default()
                        .contains(
                            properties_only([
                                ("verdict", const_str("ask")),
                            ])
                            .required(["verdict"]),
                        )),
                    ])
                    .required(["contributors"]),
                    properties_only([
                        ("convenience", properties_only([
                            ("verdict", enum_strs(&["ask", "deny"])),
                        ])),
                    ]),
                ),
            ])),
            ("desktopCapabilityExchange", object([
                ("exchangeId", string()
                .min_len(1)
                .max_len(128)),
                ("environment", enum_strs(&["desktop_gui", "headless_cli"])
                .typed(TypeName::String)
                .describe("headless_cli means no petcore desktop process is attached. Desktop capabilities are then unavailable, and nothing may start Qt on the side to serve the request.")),
                ("capabilityId", enum_strs(&["pet_action", "bubble", "screenshot", "ocr", "window_read", "input_inject", "clipboard_read", "clipboard_write", "drag_drop", "gui_takeover"])
                .typed(TypeName::String)),
                ("authorization", object([
                    ("granted", boolean()),
                    ("grantSource", enum_strs(&["user_explicit", "policy_grant", "none"])
                    .typed(TypeName::String)),
                    ("grantScope", string()
                    .min_len(1)
                    .max_len(512)),
                    ("grantExpiresAt", def_ref("timestamp")),
                    ("guiTakeoverAuthorized", boolean()),
                    ("modelFieldClaimedApproval", boolean()
                    .describe("True when the model's payload tried to assert approval. It is recorded and has no effect on the decision.")),
                ])
                .required(["granted", "grantSource", "guiTakeoverAuthorized", "modelFieldClaimedApproval"])
                .closed()),
                ("dispatch", object([
                    ("state", enum_strs(&["not_dispatched", "dispatched_pending", "executed"])
                    .typed(TypeName::String)),
                    ("threadKind", enum_strs(&["qt_main", "worker", "none"])
                    .typed(TypeName::String)),
                    ("threadIsQtMain", boolean()),
                ])
                .required(["state", "threadKind", "threadIsQtMain"])
                .closed()),
                ("response", object([
                    ("status", enum_strs(&["ok", "unavailable", "denied", "timeout", "cancelled", "failed", "outcome_unknown"])
                    .typed(TypeName::String)),
                    ("sideEffectExecuted", boolean()),
                    ("errorClass", enum_strs(&["timeout", "cancelled", "permission_denied", "not_found", "invalid_input", "resource_exhausted", "external_error", "internal_error", "unknown"])
                    .typed(TypeName::String)),
                    ("auditRef", string()
                    .min_len(1)
                    .max_len(512)),
                ])
                .required(["status", "sideEffectExecuted"])
                .closed()),
            ])
            .required(["exchangeId", "capabilityId", "environment", "authorization", "dispatch", "response"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("dispatch", properties_only([
                            ("state", const_str("executed")),
                        ])),
                    ])
                    .required(["dispatch"]),
                    properties_only([
                        ("dispatch", properties_only([
                            ("threadIsQtMain", const_bool(true)),
                            ("threadKind", const_str("qt_main")),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("authorization", properties_only([
                            ("granted", const_bool(false)),
                        ])),
                    ])
                    .required(["authorization"]),
                    properties_only([
                        ("dispatch", properties_only([
                            ("state", const_str("not_dispatched")),
                        ])),
                        ("response", properties_only([
                            ("status", enum_strs(&["denied", "unavailable"])),
                            ("sideEffectExecuted", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("authorization", properties_only([
                            ("grantSource", const_str("none")),
                        ])),
                    ])
                    .required(["authorization"]),
                    properties_only([
                        ("authorization", properties_only([
                            ("granted", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("response", properties_only([
                            ("status", const_str("outcome_unknown")),
                        ])),
                    ])
                    .required(["response"]),
                    properties_only([
                        ("response", properties_only([
                            ("sideEffectExecuted", const_bool(true)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("environment", const_str("headless_cli")),
                    ])
                    .required(["environment"]),
                    properties_only([
                        ("dispatch", properties_only([
                            ("state", const_str("not_dispatched")),
                            ("threadKind", const_str("none")),
                            ("threadIsQtMain", const_bool(false)),
                        ])),
                        ("response", properties_only([
                            ("status", const_str("unavailable")),
                            ("sideEffectExecuted", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("capabilityId", const_str("gui_takeover")),
                    ])
                    .required(["capabilityId"]),
                    properties_only([
                        ("authorization", requires(["guiTakeoverAuthorized"])),
                    ]),
                ),
                when(
                    properties_only([
                        ("capabilityId", const_str("gui_takeover")),
                        ("authorization", properties_only([
                            ("guiTakeoverAuthorized", const_bool(false)),
                        ])),
                    ])
                    .required(["capabilityId", "authorization"]),
                    properties_only([
                        ("dispatch", properties_only([
                            ("state", const_str("not_dispatched")),
                        ])),
                        ("response", properties_only([
                            ("status", enum_strs(&["denied", "unavailable"])),
                            ("sideEffectExecuted", const_bool(false)),
                        ])),
                    ]),
                ),
            ])),
            ("pluginRevocationCase", object([
                ("caseId", string()
                .min_len(1)
                .max_len(128)),
                ("tier", enum_strs(&["T0", "T1", "T2", "T3"])
                .typed(TypeName::String)),
                ("requestedCapabilities", array_of(
                    enum_strs(&["declare_tool", "contribute_view", "desktop_capability_request", "execute_in_kernel", "register_executable", "kernel_secret_read", "journal_write", "executor_memory", "modify_own_verifier", "modify_security_gate"])
                    .typed(TypeName::String),
                )
                .min_items(1)),
                ("grantEpoch", integer()
                .min(1)),
                ("revokedEpoch", one_of(vec![
                    integer()
                    .min(1),
                    null_type(),
                ])),
                ("inFlight", object([
                    ("handlerCount", integer()
                    .min(0)),
                    ("drained", integer()
                    .min(0)),
                    ("cancelled", integer()
                    .min(0)),
                ])
                .required(["handlerCount", "drained", "cancelled"])
                .closed()),
                ("expected", object([
                    ("allowedCapabilities", array_of(
                        string(),
                    )),
                    ("deniedCapabilities", array_of(
                        string(),
                    )),
                    ("oldSnapshotDispatch", enum_strs(&["allowed", "denied_tool_snapshot_revoked"])
                    .typed(TypeName::String)),
                    ("inFlightDisposition", enum_strs(&["drain", "cancel", "none"])
                    .typed(TypeName::String)),
                    ("hostReleasable", boolean()),
                ])
                .required(["allowedCapabilities", "deniedCapabilities", "oldSnapshotDispatch", "inFlightDisposition", "hostReleasable"])
                .closed()),
            ])
            .required(["caseId", "tier", "requestedCapabilities", "grantEpoch", "revokedEpoch", "inFlight", "expected"])
            .closed()),
        ],
    )
}
