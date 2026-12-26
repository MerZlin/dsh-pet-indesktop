//! `turn-lifecycle.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/turn-lifecycle.schema.json (frozen by G1-10).
use crate::schema::*;

/// `toolResolution`'s three borrowed enums, shared with the events contract so the wire
/// node and the document node cannot drift.
pub fn tool_effect_class_node() -> Node {
    enum_strs(&["read", "write", "delete", "network", "execute", "desktop"]).typed(TypeName::String)
}

pub fn tool_outcome_node() -> Node {
    enum_strs(&[
        "not_started",
        "succeeded",
        "failed",
        "cancelled_quiescent",
        "outcome_unknown",
    ])
    .typed(TypeName::String)
}

pub fn pair_state_node() -> Node {
    enum_strs(&["paired", "unpaired_synthetic", "audit_only"]).typed(TypeName::String)
}

/// The 19-field cancel payload (`cancelPayload`).
///
/// Shared with `events.schema.json`: the harness publishes exactly this object on the
/// wire so a `serve` client reads the same record the store holds. One declaration,
/// two documents — a copy per document would be a second source of truth for the
/// fields the client is supposed to check.
pub fn cancel_payload_node() -> Node {
    object([
                    ("cancelReason", enum_strs(&["user_stop", "parent_cancel", "owner_destroy", "system_timeout"])
                    .typed(TypeName::String)),
                    ("requestedBy", enum_strs(&["user", "parent_turn", "owner_process", "watchdog"])
                    .typed(TypeName::String)),
                    ("requestedAt", def_ref("timestamp")),
                    ("ackAt", def_ref("timestamp")),
                    ("quiescentAt", one_of(vec![
                        def_ref("timestamp"),
                        null_type(),
                    ])),
                    ("summaryKind", const_str("deterministic_no_model")
                    .describe("The cancelled branch closes with a deterministic summary of already-committed facts. It never calls the model to finalize.")),
                    ("modelCallsAfterCancel", const_int(0)
                    .describe("Structural: a cancel branch cannot record a model call after cancelRequested.")),
                    ("finalizationAttemptsAfterCancel", const_int(0)),
                    ("toolResolutions", array_of(
                        def_ref("toolResolution"),
                    )
                    .min_items(0)),
                    ("partialResultsDigest", def_ref("digest")),
                    ("partialResultsRef", one_of(vec![
                        def_ref("blobRef"),
                        null_type(),
                    ])),
                    ("logicalResultSettled", const_bool(true)),
                    ("executionQuiescent", boolean()
                    .describe("Attested stop for the whole turn: all(resolutions) when quiescenceAttested=true, false otherwise. Kept separate from sideEffectUnknown because an unknown result is not evidence of a running process.")),
                    ("sideEffectUnknown", boolean()),
                    ("pendingApprovalIds", array_of(
                        def_ref("namespacedId"),
                    )),
                    ("gracefulWindowMs", integer()
                    .min(0)
                    .describe("How long cooperative cancellation was actually given before any escalation, in milliseconds. `0` is the honest value for a harness that only ever asks the tool to stop and never escalates; a non-zero value asserts that the wait really happened.")),
                    ("forcedTermination", boolean()
                    .describe("True only when the owner or watchdog actually killed the process tree because cooperative cancellation did not land. A cooperative-only harness reports `false` and keeps the unproven stop in `executionQuiescent`/`reconcileRequired` instead of borrowing a kill it never performed.")),
                    ("cascadedChildTurns", integer()
                    .min(0)
                    .describe("Child turns this cancel cascaded to. `0` when the harness has no child turns; a non-zero value asserts a cascade that really happened.")),
                    ("reconcileOwner", enum_strs(&["current_process", "next_start"])
                    .typed(TypeName::String)
                    .describe("Who performs reconcile for the operations left unknown. A destroyed owner leaves it to the next start; nothing may pretend it was reconciled.")),
                    ("partialFacts", array_of(
                        string()
                        .min_len(1)
                        .max_len(512),
                    )
                    .describe("The deterministic fact list the partial-results summary is built from. Same facts must produce the same digest, and a cancel branch may not summarize anything that is not in this list.")),
                    ("quiescenceAttested", boolean()
                    .describe("Whether the cancelling owner was alive and able to attest quiescence at all. owner_destroy cannot: the process that would have reported is the one that died, so the turn says \"unattested\" instead of pretending either \"stopped\" or \"still running\". false forces executionQuiescent=false (conservative), and a true executionQuiescent requires true here.")),
                ])
                .required(["cancelReason", "requestedBy", "requestedAt", "ackAt", "summaryKind", "modelCallsAfterCancel", "finalizationAttemptsAfterCancel", "toolResolutions", "partialResultsDigest", "partialResultsRef", "logicalResultSettled", "executionQuiescent", "sideEffectUnknown", "gracefulWindowMs", "forcedTermination", "cascadedChildTurns", "reconcileOwner", "partialFacts", "quiescenceAttested"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("cancelReason", const_str("user_stop")),
                        ])
                        .required(["cancelReason"]),
                        properties_only([
                            ("requestedBy", const_str("user")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("cancelReason", const_str("parent_cancel")),
                        ])
                        .required(["cancelReason"]),
                        properties_only([
                            ("requestedBy", const_str("parent_turn")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("cancelReason", const_str("owner_destroy")),
                        ])
                        .required(["cancelReason"]),
                        properties_only([
                            ("requestedBy", const_str("owner_process")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("cancelReason", const_str("system_timeout")),
                        ])
                        .required(["cancelReason"]),
                        properties_only([
                            ("requestedBy", const_str("watchdog")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("quiescenceAttested", const_bool(false)),
                        ])
                        .required(["quiescenceAttested"]),
                        properties_only([
                            ("executionQuiescent", const_bool(false)),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("cancelReason", const_str("owner_destroy")),
                        ])
                        .required(["cancelReason"]),
                        properties_only([
                            ("quiescenceAttested", const_bool(false)),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("executionQuiescent", const_bool(true)),
                        ])
                        .required(["executionQuiescent"]),
                        properties_only([
                            ("quiescenceAttested", const_bool(true)),
                        ])
                        .required(["quiescenceAttested"]),
                    ),
                ])
}

/// One per dispatched operation (`toolResolution`), likewise shared with the events
/// contract so the wire shape and the record shape cannot drift.
pub fn tool_resolution_node() -> Node {
    object([
                    ("operationId", def_ref("namespacedId")),
                    ("toolName", string()
                    .min_len(1)
                    .max_len(128)),
                    ("effectClass", def_ref("toolEffectClass")),
                    ("toolState", enum_strs(&["not_started", "started_cooperative", "started_uncooperative", "completed_uncommitted", "committed_before_cancel"])
                    .typed(TypeName::String)),
                    ("outcome", def_ref("toolOutcome")),
                    ("pairState", def_ref("pairState")),
                    ("syntheticResult", boolean()),
                    ("executionQuiescent", boolean()
                    .describe("Attested physical stop, orthogonal to outcome. outcome_unknown does not imply false: a tool whose process already ended (completed_uncommitted) is quiescent even though its effect cannot be classified, and an uncooperative tool that is still running is not quiescent even though its result will be known. false reads as \"not attested stopped\", so the conflicting lease stays held.")),
                    ("leaseReleased", boolean()),
                    ("sideEffectUnknown", boolean()),
                    ("reconcileRequired", boolean()),
                    ("lateResultPolicy", enum_strs(&["audit_only", "not_applicable"])
                    .typed(TypeName::String)),
                    ("quiescentAt", one_of(vec![
                        def_ref("timestamp"),
                        null_type(),
                    ])),
                ])
                .required(["operationId", "toolName", "effectClass", "toolState", "outcome", "pairState", "syntheticResult", "executionQuiescent", "leaseReleased", "sideEffectUnknown", "reconcileRequired", "lateResultPolicy"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("syntheticResult", const_bool(true)),
                        ])
                        .required(["syntheticResult"]),
                        properties_only([
                            ("toolState", const_str("not_started")),
                            ("outcome", const_str("not_started")),
                            ("pairState", const_str("unpaired_synthetic")),
                            ("sideEffectUnknown", const_bool(false)),
                            ("reconcileRequired", const_bool(false)),
                            ("leaseReleased", const_bool(false)),
                            ("lateResultPolicy", const_str("not_applicable")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("toolState", const_str("not_started")),
                        ])
                        .required(["toolState"]),
                        properties_only([
                            ("outcome", const_str("not_started")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("leaseReleased", const_bool(true)),
                        ])
                        .required(["leaseReleased"]),
                        properties_only([
                            ("executionQuiescent", const_bool(true)),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("toolState", const_str("completed_uncommitted")),
                        ])
                        .required(["toolState"]),
                        properties_only([
                            ("outcome", const_str("outcome_unknown")),
                            ("pairState", const_str("audit_only")),
                            ("syntheticResult", const_bool(false)),
                            ("sideEffectUnknown", const_bool(true)),
                            ("reconcileRequired", const_bool(true)),
                            ("lateResultPolicy", const_str("audit_only")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("toolState", const_str("committed_before_cancel")),
                        ])
                        .required(["toolState"]),
                        properties_only([
                            ("outcome", enum_strs(&["succeeded", "failed"])),
                            ("pairState", const_str("paired")),
                            ("syntheticResult", const_bool(false)),
                            ("reconcileRequired", const_bool(false)),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("outcome", const_str("outcome_unknown")),
                        ])
                        .required(["outcome"]),
                        properties_only([
                            ("pairState", const_str("audit_only")),
                            ("sideEffectUnknown", const_bool(true)),
                            ("reconcileRequired", const_bool(true)),
                            ("lateResultPolicy", const_str("audit_only")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("outcome", enum_strs(&["not_started", "succeeded", "failed", "cancelled_quiescent"])),
                        ])
                        .required(["outcome"]),
                        properties_only([
                            ("executionQuiescent", const_bool(true)),
                        ])
                        .describe("A settled result can only be claimed after execution stopped. tool.schema.json pins the same four values to executionQuiescent=true; outcome_unknown is deliberately absent from both lists (permission.md P52)."),
                    ),
                    when(
                        properties_only([
                            ("toolState", const_str("started_uncooperative")),
                            ("outcome", const_str("outcome_unknown")),
                        ])
                        .required(["toolState", "outcome"]),
                        properties_only([
                            ("executionQuiescent", const_bool(false)),
                        ])
                        .describe("A tool that cannot be interrupted and whose result is unknown cannot be attested stopped: the process that would have reported the stop is the one that is still running. So this combination pins quiescent=false. Compare completed_uncommitted below, where the tool itself reported completion and the process is gone."),
                    ),
                    when(
                        properties_only([
                            ("toolState", const_str("completed_uncommitted")),
                            ("outcome", const_str("outcome_unknown")),
                        ])
                        .required(["toolState", "outcome"]),
                        properties_only([
                            ("executionQuiescent", const_bool(true)),
                        ])
                        .describe("The tool reported that it finished, so execution is attested stopped even though the result was not committed. outcome_unknown therefore means \"effect unclassifiable\", not \"still running\"."),
                    ),
                ])
}

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/turn-lifecycle.schema.json",
        "G1-7 turn terminal, cancel resolution, finalization, budget and undo records",
        def_ref("turnLifecycleRecord")
                .describe("Structural contract for the four turn terminal states, the four view projections that must agree with them, cancel resolution per tool state, bounded finalization with at most one controlled downgrade, budget snapshots that are not round counters, recovery decisions that never resume the loop, and the undo-as-fork decision. Structural rules live here; cross-record and semantic rules are numbered in turn-lifecycle.md and budget.md and are checked by rule id. A record that passes this schema can still violate the contract: that is the point of the schema/rule split.")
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
            .closed()),
            ("identity", object([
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
            ("completedReasonCodes", array_of(
                all_of(vec![
                    def_ref("reasonCode"),
                    properties_only([
                        ("code", const_str("completed_verified")),
                    ]),
                ]),
            )
            .min_items(1)
            .unique()),
            // The fifth terminal state's own registry: exactly one code, and — unlike the
            // other four states — every entry must carry a detail. `completed_verified` is
            // deliberately absent: "delivered without criteria" and "verified" are
            // different facts, so a delivered_unverified record cannot borrow a success
            // code (W30-N07 ruling, 2026-11-17).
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
            ("failedReasonCodes", array_of(
                all_of(vec![
                    def_ref("reasonCode"),
                    properties_only([
                        ("code", enum_strs(&["length_limit_exhausted", "reasoning_only_no_text", "empty_response", "finalization_timeout", "provider_error", "budget_parent_exhausted", "stream_idle_timeout", "verification_failed", "verification_inconclusive", "tool_policy_denied", "context_overflow_unrecoverable", "side_effect_unknown_unresolved", "interrupted_by_restart", "storage_busy", "internal_error"])
                            .describe("stream_idle_timeout is emitted only when the host opts into the stream-idle watchdog. The watchdog is off by default, leaving the original deadline in effect.")),
                        ("detail", string()
                        .min_len(1)
                        .max_len(1024)),
                    ])
                    .required(["code", "detail"]),
                ]),
            )
            .min_items(1)
            .unique()),
            ("cancelledReasonCodes", array_of(
                all_of(vec![
                    def_ref("reasonCode"),
                    properties_only([
                        ("code", enum_strs(&["user_cancelled", "parent_cancelled", "owner_destroyed", "system_timeout", "side_effect_unknown_unresolved", "quiescence_pending"])),
                        ("detail", string()
                        .min_len(1)
                        .max_len(1024)),
                    ])
                    .required(["code", "detail"]),
                ]),
            )
            .min_items(1)
            .unique()),
            ("budgetReasonCodes", array_of(
                all_of(vec![
                    def_ref("reasonCode"),
                    properties_only([
                        ("code", enum_strs(&["budget_tokens", "budget_wall_clock", "budget_cost", "budget_user_limit", "budget_repeat_fingerprint", "budget_consecutive_failures", "budget_no_effective_progress", "budget_tool_resources"])),
                        ("detail", string()
                        .min_len(1)
                        .max_len(1024)),
                    ])
                    .required(["code", "detail"]),
                ]),
            )
            .min_items(1)
            .unique()),
            ("terminalState", enum_strs(&["completed", "failed", "cancelled", "budget_exhausted", "delivered_unverified"])
            .typed(TypeName::String)
            .describe("Exactly five terminal states. There is no sixth 'partial' or 'aborted' state: partiality is expressed by partialResultsRef/pendingItems plus a reason code, not by inventing a state. `delivered_unverified` is the fifth (W30-N07): it says the answer was delivered and nothing independently judged it — it never claims the goal was met, the facts are right or the artifacts are good, and it is not a slot for 'partly done' or a fallback for anything that failed.")),
            ("viewKind", enum_strs(&["ui_panel", "session_record", "job_record", "headless_receipt"])
            .typed(TypeName::String)
            .describe("The four views that must reproduce the authority's terminalState and reasonCodes. A view is a projection, never a second source of truth.")),
            ("toolEffectClass", tool_effect_class_node()),
            ("toolOutcome", tool_outcome_node()),
            ("pairState", pair_state_node()),
            ("turnLifecycleRecord", object([
                ("recordKind", enum_strs(&["turn_terminal", "terminal_projection", "cancel_resolution", "finalization_attempt", "budget_snapshot", "resume_decision", "undo_fork", "undo_capability"])
                .typed(TypeName::String)),
                ("schemaVersion", const_str("g1-turn-lifecycle-v1")),
                ("recordId", def_ref("namespacedId")),
                ("turnId", def_ref("namespacedId")),
                ("identity", def_ref("identity")),
                ("recordedAt", def_ref("timestamp")),
                ("terminal", def_ref("terminalPayload")),
                ("projection", def_ref("projectionPayload")),
                ("cancel", def_ref("cancelPayload")),
                ("finalization", def_ref("finalizationPayload")),
                ("budget", def_ref("budgetPayload")),
                ("budgetMeasurement", def_ref("budgetMeasurement")),
                ("resume", def_ref("resumePayload")),
                ("undo", def_ref("undoPayload")),
                ("undoCapability", def_ref("undoCapabilityPayload")),
            ])
            .required(["recordKind", "schemaVersion", "recordId", "recordedAt"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("recordKind", const_str("turn_terminal")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("projection", bool_schema(false)),
                        ("cancel", bool_schema(false)),
                        ("finalization", bool_schema(false)),
                        ("budget", bool_schema(false)),
                        ("resume", bool_schema(false)),
                        ("undo", bool_schema(false)),
                        ("undoCapability", bool_schema(false)),
                    ])
                    .required(["turnId", "identity", "terminal"]),
                ),
                when(
                    properties_only([
                        ("recordKind", const_str("terminal_projection")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("terminal", bool_schema(false)),
                        ("cancel", bool_schema(false)),
                        ("finalization", bool_schema(false)),
                        ("budget", bool_schema(false)),
                        ("resume", bool_schema(false)),
                        ("undo", bool_schema(false)),
                        ("undoCapability", bool_schema(false)),
                    ])
                    .required(["turnId", "identity", "projection"]),
                ),
                when(
                    properties_only([
                        ("recordKind", const_str("cancel_resolution")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("terminal", bool_schema(false)),
                        ("projection", bool_schema(false)),
                        ("finalization", bool_schema(false)),
                        ("budget", bool_schema(false)),
                        ("resume", bool_schema(false)),
                        ("undo", bool_schema(false)),
                        ("undoCapability", bool_schema(false)),
                    ])
                    .required(["turnId", "identity", "cancel"]),
                ),
                when(
                    properties_only([
                        ("recordKind", const_str("finalization_attempt")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("terminal", bool_schema(false)),
                        ("projection", bool_schema(false)),
                        ("cancel", bool_schema(false)),
                        ("budget", bool_schema(false)),
                        ("resume", bool_schema(false)),
                        ("undo", bool_schema(false)),
                        ("undoCapability", bool_schema(false)),
                    ])
                    .required(["turnId", "identity", "finalization"]),
                ),
                // A budget snapshot is one of two shapes, and the contract says which is
                // which instead of letting them look alike (D4.5-A7):
                //
                // * `budget` is the eight-dimension projection of `contracts/budget.md` —
                //   what a build that meters progress, repetition, failure classes, cost
                //   and user token budgets can state;
                // * `budgetMeasurement` is what a build that meters **six** dimensions
                //   (tokens, wall clock, model requests, progress stall, repeat
                //   fingerprints, failure streaks) can state honestly, with the
                //   dimensions it does not meter named in `notMetered`.
                //
                // This build produces the second. The first is not produced anywhere, and
                // inventing values for the unmetered dimensions is the one thing a budget
                // record must never do.
                when(
                    properties_only([
                        ("recordKind", const_str("budget_snapshot")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("terminal", bool_schema(false)),
                        ("projection", bool_schema(false)),
                        ("cancel", bool_schema(false)),
                        ("finalization", bool_schema(false)),
                        ("resume", bool_schema(false)),
                        ("undo", bool_schema(false)),
                        ("undoCapability", bool_schema(false)),
                    ])
                    .required(["turnId", "identity"])
                    .and_all_of(vec![one_of(vec![
                        requires(["budget"]),
                        requires(["budgetMeasurement"]),
                    ])]),
                ),
                when(
                    properties_only([
                        ("recordKind", const_str("resume_decision")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("terminal", bool_schema(false)),
                        ("projection", bool_schema(false)),
                        ("cancel", bool_schema(false)),
                        ("finalization", bool_schema(false)),
                        ("budget", bool_schema(false)),
                        ("undo", bool_schema(false)),
                        ("undoCapability", bool_schema(false)),
                    ])
                    .required(["turnId", "identity", "resume"]),
                ),
                when(
                    properties_only([
                        ("recordKind", const_str("undo_fork")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("terminal", bool_schema(false)),
                        ("projection", bool_schema(false)),
                        ("cancel", bool_schema(false)),
                        ("finalization", bool_schema(false)),
                        ("budget", bool_schema(false)),
                        ("resume", bool_schema(false)),
                        ("undoCapability", bool_schema(false)),
                    ])
                    .required(["turnId", "identity", "undo"]),
                ),
                when(
                    properties_only([
                        ("recordKind", const_str("undo_capability")),
                    ])
                    .required(["recordKind"]),
                    properties_only([
                        ("terminal", bool_schema(false)),
                        ("projection", bool_schema(false)),
                        ("cancel", bool_schema(false)),
                        ("finalization", bool_schema(false)),
                        ("budget", bool_schema(false)),
                        ("resume", bool_schema(false)),
                        ("undo", bool_schema(false)),
                    ])
                    .required(["undoCapability"]),
                ),
            ])),
            ("terminalPayload", object([
                ("turnId", def_ref("namespacedId")),
                ("terminalState", def_ref("terminalState")),
                ("reasonCodes", array_of(
                    def_ref("reasonCode"),
                )
                .min_items(1)
                .unique()
                .describe("The same structured array that every view must reproduce. State-specific codes and mandatory details are enforced per state below; the identical-array rule lives in turn-lifecycle.md L5.")),
                ("loopExit", object([
                    ("condition", enum_strs(&["verified_complete", "delivery_without_verification", "cannot_continue", "user_cancel", "budget_triggered"])
                    .typed(TypeName::String)
                    .describe("The only five ways the tool loop may be left. The mapping to terminalState is fixed structurally below, so a 'ran out of rounds' exit has no representation. `delivery_without_verification` is the fifth exit (W30-N07): the loop stopped with a delivered answer and no independent criterion judged it — a turn that declared a criterion and could not be judged keeps `cannot_continue` + `verification_inconclusive`, never this one.")),
                    ("decidedAt", def_ref("timestamp")),
                    ("detail", string()
                    .max_len(1024)),
                ])
                .required(["condition", "decidedAt"])
                .closed()),
                ("quiescence", object([
                    ("cancelRequested", boolean()),
                    ("logicalResultSettled", const_bool(true)
                    .describe("Publishing a terminal record settles the logical turn by definition. Physical quiescence is a separate boolean and is never inferred from this one.")),
                    ("executionQuiescent", boolean()),
                    ("sideEffectUnknown", boolean()),
                ])
                .required(["cancelRequested", "logicalResultSettled", "executionQuiescent", "sideEffectUnknown"])
                .closed()),
                ("finalization", object([
                    ("attempts", integer()
                    .min(0)
                    .max(3)
                    .describe("Number of bounded downgrade/continuation attempts consumed. At most three per turn.")),
                    ("phaseRequired", boolean()),
                    ("phaseCompleted", boolean()
                    .describe("True when the finalization phase reached a bounded end (text delivered, or bound exhausted). It does not mean the answer succeeded; the reason codes say that.")),
                    ("deadlineMs", integer()
                    .min(1)),
                    ("elapsedMs", integer()
                    .min(0)),
                ])
                .required(["attempts", "phaseRequired", "phaseCompleted"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("phaseRequired", const_bool(true)),
                        ])
                        .required(["phaseRequired"]),
                        requires(["deadlineMs", "elapsedMs"]),
                    ),
                ])),
                ("projectionDigest", def_ref("digest")
                .describe("g1-cjson-v1 digest of {turnId, terminalState, reasonCodes}. Every view must reproduce it, so a view cannot quietly drop, add or reorder codes.")),
                ("verificationId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])
                .describe("Required for completed: completion is closed by an independent verification result (G1-2 V5), never by the model's own claim.")),
                ("partialResultsRef", one_of(vec![
                    def_ref("blobRef"),
                    null_type(),
                ])
                .describe("Verified partial results survive a failed/cancelled/budget terminal state. Only a no-progress turn may leave this null.")),
                ("pendingItems", array_of(
                    string()
                    .max_len(512),
                )),
                ("budgetSnapshotRef", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])),
            ])
            .required(["turnId", "terminalState", "reasonCodes", "loopExit", "quiescence", "finalization", "projectionDigest", "verificationId", "partialResultsRef", "pendingItems", "budgetSnapshotRef"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("terminalState", const_str("completed")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("reasonCodes", def_ref("completedReasonCodes")),
                        ("verificationId", def_ref("namespacedId")),
                        ("loopExit", properties_only([
                            ("condition", const_str("verified_complete")),
                        ])),
                        ("finalization", properties_only([
                            ("phaseRequired", const_bool(true)),
                            ("phaseCompleted", const_bool(true)),
                        ])),
                    ])
                    .required(["verificationId"]),
                ),
                // The fifth state (W30-N07): delivered, never independently verified. Each
                // clause here is what keeps it from becoming a cheap `completed` — the
                // reference must be *explicitly* null, the only admitted code names the
                // missing criterion and carries a detail, the exit is its own condition,
                // and the quiescence block has to say this was neither a cancel nor an
                // unresolved side effect nor a budget wrap-up.
                when(
                    properties_only([
                        ("terminalState", const_str("delivered_unverified")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("reasonCodes", def_ref("deliveredUnverifiedReasonCodes")),
                        ("verificationId", null_type()),
                        ("budgetSnapshotRef", null_type()),
                        ("loopExit", properties_only([
                            ("condition", const_str("delivery_without_verification")),
                        ])),
                        ("quiescence", properties_only([
                            ("cancelRequested", const_bool(false)),
                            ("executionQuiescent", const_bool(true)),
                            ("sideEffectUnknown", const_bool(false)),
                        ])),
                        ("finalization", properties_only([
                            ("phaseRequired", const_bool(true)),
                            ("phaseCompleted", const_bool(true)),
                        ])),
                    ])
                    .required(["verificationId"]),
                ),
                when(
                    properties_only([
                        ("terminalState", const_str("failed")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("reasonCodes", def_ref("failedReasonCodes")),
                        ("loopExit", properties_only([
                            ("condition", const_str("cannot_continue")),
                        ])),
                        ("finalization", properties_only([
                            ("phaseRequired", const_bool(true)),
                            ("phaseCompleted", const_bool(true)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("terminalState", const_str("cancelled")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("reasonCodes", def_ref("cancelledReasonCodes")),
                        ("loopExit", properties_only([
                            ("condition", const_str("user_cancel")),
                        ])),
                        ("quiescence", properties_only([
                            ("cancelRequested", const_bool(true)),
                        ])),
                        ("finalization", properties_only([
                            ("attempts", const_int(0)),
                            ("phaseRequired", const_bool(false)),
                            ("phaseCompleted", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("terminalState", const_str("budget_exhausted")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("reasonCodes", def_ref("budgetReasonCodes")),
                        ("budgetSnapshotRef", def_ref("namespacedId")),
                        ("loopExit", properties_only([
                            ("condition", const_str("budget_triggered")),
                        ])),
                        ("finalization", properties_only([
                            ("phaseRequired", const_bool(true)),
                            ("phaseCompleted", const_bool(true)),
                        ])),
                    ])
                    .required(["budgetSnapshotRef"]),
                ),
            ])),
            ("projectionPayload", object([
                ("view", def_ref("viewKind")),
                ("sourceEventId", def_ref("namespacedId")
                .describe("The authority record this view was derived from. A view without a source is a second truth.")),
                ("turnId", def_ref("namespacedId")),
                ("terminalState", def_ref("terminalState")),
                ("reasonCodes", array_of(
                    def_ref("reasonCode"),
                )
                .min_items(1)
                .unique()),
                ("projectionDigest", def_ref("digest")),
                ("canonicalizationVersion", const_str("g1-cjson-v1")),
                ("renderedAt", def_ref("timestamp")),
                ("humanTextRef", string()
                .min_len(1)
                .max_len(512)
                .describe("Optional human rendering. It is a supplement to the codes, never a replacement: a view carrying only prose fails L5.")),
                ("progressState", enum_strs(&["ended", "running", "not_applicable"])
                .typed(TypeName::String)
                .describe("A terminal projection may not still describe itself as running; that is the 'job still says it is composing an answer' failure.")),
                ("exitCode", integer()
                .min(0)
                .max(255)),
            ])
            .required(["view", "sourceEventId", "turnId", "terminalState", "reasonCodes", "projectionDigest", "renderedAt"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("view", const_str("headless_receipt")),
                    ])
                    .required(["view"]),
                    properties_only([
                        ("progressState", const_str("not_applicable")),
                    ])
                    .required(["exitCode"]),
                ),
                when(
                    properties_only([
                        ("view", enum_strs(&["ui_panel", "job_record"])),
                    ])
                    .required(["view"]),
                    properties_only([
                        ("progressState", const_str("ended")),
                    ])
                    .required(["progressState"]),
                ),
                when(
                    properties_only([
                        ("view", const_str("session_record")),
                    ])
                    .required(["view"]),
                    properties_only([
                        ("progressState", const_str("not_applicable")),
                    ]),
                ),
            ])),
            ("toolResolution", tool_resolution_node()),
            ("cancelPayload", cancel_payload_node()),
            ("finalizationPayload", object([
                ("turnId", def_ref("namespacedId")),
                ("attemptIndex", integer()
                .min(0)
                .max(3)
                .describe("0 = the ordinary finalization request. 1..=3 = a bounded controlled downgrade/continuation attempt.")),
                ("trigger", enum_strs(&["verified_complete", "length", "truncated_tool_call", "cannot_continue", "budget_wrapup"])
                .typed(TypeName::String)
                .describe("Why finalization started. verified_complete / cannot_continue / budget_wrapup are the three non-cancel loop exits (user_cancel never reaches finalization); length and truncated_tool_call are the output-limit classifications. **Produced by this build: `length` and `budget_wrapup` only** — this implementation enters finalization for output-limit and budget wrap-up, and writes no record for the other three. They stay admitted because the loop-exit vocabulary is shared with `loopExit.condition`; a producer for them is not a missing feature, so do not wire one without a record that actually exists (D4.5-A8).")),
                ("observed", object([
                    ("finishReason", enum_strs(&["stop", "length", "tool_use", "content_filter", "error", "cancelled"])
                    .typed(TypeName::String)),
                    ("textBlocks", integer()
                    .min(0)),
                    ("reasoningBlocks", integer()
                    .min(0)),
                    ("outputTokens", integer()
                    .min(0)),
                    ("maxOutputTokens", integer()
                    .min(1)),
                ])
                .required(["finishReason", "textBlocks", "reasoningBlocks", "outputTokens", "maxOutputTokens"])
                .closed()),
                ("classification", enum_strs(&["reasoning_only_length", "length_with_text", "normal_completion", "provider_error"])
                .typed(TypeName::String)
                .describe("This attempt's own answer, not the one that triggered it. `verification_incomplete` was withdrawn in D4.5-A8: no code path produced it, and the rule it served (a non-length problem must not be downgraded) is expressed by `provider_error`, which is produced.")),
                ("request", object([
                    ("requestId", def_ref("namespacedId")),
                    ("reasoningEnabled", boolean()),
                    ("maxOutputTokens", integer()
                    .min(1)),
                    ("contextRevision", integer()
                    .min(0)),
                    ("cacheEpoch", string()
                    .min_len(1)
                    .max_len(128)),
                ])
                .required(["requestId", "reasoningEnabled", "maxOutputTokens", "contextRevision", "cacheEpoch"])
                .closed()),
                ("downgrade", object([
                    ("applied", boolean()),
                    ("kind", enum_strs(&["none", "disable_reasoning", "continuation"])
                    .typed(TypeName::String)),
                    ("maxTokensUnchanged", const_bool(true)
                    .describe("A downgrade never silently raises max_tokens. Raising the output budget is a user-visible budget amendment, not a downgrade.")),
                    ("replayedSteering", const_bool(false)),
                    ("replayedToolCalls", const_bool(false)),
                    ("performedWrites", const_bool(false)),
                    ("notice", string()
                    .max_len(512)),
                ])
                .required(["applied", "kind", "maxTokensUnchanged", "replayedSteering", "replayedToolCalls", "performedWrites"])
                .closed()),
                ("effects", object([
                    ("toolCallsStarted", const_int(0)),
                    ("writes", const_int(0)),
                    ("steeringReplays", const_int(0)),
                ])
                .required(["toolCallsStarted", "writes", "steeringReplays"])
                .closed()),
                ("outcome", enum_strs(&["recovered_text", "still_length", "failed_other", "bounded_timeout"])
                .typed(TypeName::String)),
                ("bounded", object([
                    ("deadlineMs", integer()
                    .min(0)
                    .describe("The effective absolute deadline in milliseconds, 0 when the attempt was bounded only by the request/idle policy.")),
                    ("elapsedMs", integer()
                    .min(0)),
                ])
                .required(["deadlineMs", "elapsedMs"])
                .closed()),
                ("metering", object([
                    ("inputTokens", integer()
                    .min(0)),
                    ("outputTokens", integer()
                    .min(0)),
                    ("cachedInputTokens", one_of(vec![
                        integer()
                        .min(0),
                        null_type(),
                    ])
                    .describe("The part of inputTokens the provider reported as a cache hit; null when the provider did not report cache detail. Writing 0 for an unobserved cache is what made a fabricated 0 % hit rate look like data.")),
                    ("reasoningTokens", one_of(vec![
                        integer()
                        .min(0),
                        null_type(),
                    ])),
                    ("costMicroUsd", one_of(vec![
                        number()
                        .min(0),
                        null_type(),
                    ])),
                    ("usageRecorded", boolean()
                    .describe("True iff the provider reported usage for this attempt. An attempt that received no usage object states false with the reason below instead of claiming a measured zero.")),
                    ("usageSource", enum_strs(&["provider_reported", "provider_stream_final", "provider_missing"])
                    .typed(TypeName::String)),
                    ("missing", one_of(vec![
                        object([
                            ("reason", enum_strs(&["provider_did_not_report", "http_error_no_body", "cancelled_before_first_usage"])
                            .typed(TypeName::String)),
                        ])
                        .required(["reason"])
                        .closed(),
                        null_type(),
                    ])),
                ])
                .required(["inputTokens", "outputTokens", "cachedInputTokens", "costMicroUsd", "usageRecorded"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("usageRecorded", const_bool(false)),
                        ])
                        .required(["usageRecorded"]),
                        properties_only([
                            ("usageSource", const_str("provider_missing")),
                            ("inputTokens", const_int(0)),
                            ("outputTokens", const_int(0)),
                            ("missing", object([
                                ("reason", enum_strs(&["provider_did_not_report", "http_error_no_body", "cancelled_before_first_usage"])
                                .typed(TypeName::String)),
                            ])
                            .required(["reason"])
                            .closed()),
                        ])
                        .required(["usageSource", "missing"]),
                    ),
                    when(
                        properties_only([
                            ("usageRecorded", const_bool(true)),
                        ])
                        .required(["usageRecorded"]),
                        properties_only([
                            ("missing", null_type()),
                        ]),
                    ),
                ])
                .describe("An attempt that recorded no usage says so: usageRecorded=false, usageSource=provider_missing, zero token fields and the reason. A labelled estimate taken for the budget is never written here as a measurement (F9).")),
            ])
            .required(["turnId", "attemptIndex", "trigger", "observed", "classification", "request", "downgrade", "effects", "outcome", "bounded", "metering"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("attemptIndex", const_int(0)),
                    ])
                    .required(["attemptIndex"]),
                    properties_only([
                        ("downgrade", properties_only([
                            ("applied", const_bool(false)),
                            ("kind", const_str("none")),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("attemptIndex", one_of(vec![
                            const_int(1),
                            const_int(2),
                            const_int(3),
                        ])),
                    ])
                    .required(["attemptIndex"]),
                    properties_only([
                        ("downgrade", properties_only([
                            ("applied", const_bool(true)),
                            ("kind", enum_strs(&["disable_reasoning", "continuation"])),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("classification", const_str("reasoning_only_length")),
                    ])
                    .required(["classification"]),
                    properties_only([
                        ("observed", properties_only([
                            ("finishReason", const_str("length")),
                            ("textBlocks", const_int(0)),
                            ("reasoningBlocks", integer()
                            .min(1)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("downgrade", properties_only([
                            ("applied", const_bool(true)),
                        ])
                        .required(["applied"])),
                    ])
                    .required(["downgrade"]),
                    properties_only([
                        ("request", properties_only([
                            ("reasoningEnabled", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("outcome", const_str("recovered_text")),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("observed", properties_only([
                            ("textBlocks", integer()
                            .min(1)),
                        ])),
                    ]),
                ),
            ])),
            ("dimEffectiveProgress", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("steps")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
            ])
            .describe("Stall counter, not a success counter: observed is the number of consecutive steps that produced no new evidence/state/verification, limit is the allowed maximum. Effective progress itself is recorded positively in progress.effectiveSteps, so 'made ten useful rounds' can never look like budget exhaustion.")),
            ("dimRepeatFingerprint", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("repeats")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("longestRepeatRun", integer()
                .min(0)),
                ("repeatFingerprints", array_of(
                    object([
                        ("toolName", string()
                        .min_len(1)
                        .max_len(128)),
                        ("argumentsDigest", def_ref("digest")),
                        ("resultDigest", def_ref("digest")),
                        ("repeatCount", integer()
                        .min(2)),
                        ("countedAsProgress", const_bool(false)
                        .describe("An identical tool+arguments+result triple is never effective progress. Collapsing its display does not make it progress.")),
                    ])
                    .required(["toolName", "argumentsDigest", "resultDigest", "repeatCount", "countedAsProgress"])
                    .closed(),
                )),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
            ])),
            ("dimConsecutiveFailures", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("failures")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("byClass", object([
                    ("provider_error", integer()
                    .min(0)),
                    ("tool_failure", integer()
                    .min(0)),
                    ("permission_denied", integer()
                    .min(0)),
                    ("verification_failure", integer()
                    .min(0)),
                ])
                .required(["provider_error", "tool_failure", "permission_denied", "verification_failure"])
                .closed()),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
            ])),
            ("dimTokens", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("tokens")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("breakdown", object([
                    ("requests", integer()
                    .min(0)),
                    ("inputTokens", integer()
                    .min(0)),
                    ("outputTokens", integer()
                    .min(0)),
                    ("cachedInputTokens", one_of(vec![
                        integer()
                        .min(0),
                        null_type(),
                    ])
                    .describe("Null when any contributing request lacked a provider-reported cache detail: a sum of partly unknown figures is unknown, not smaller.")),
                    ("estimatedTokens", integer()
                    .min(0)
                    .describe("Tokens charged as a labelled estimate for requests the provider did not report on. It keeps a token gate enforceable without being counted as measured.")),
                    ("missingUsageRequests", integer()
                    .min(0)
                    .describe("Requests whose latest attempt carried no provider report; a metered breakdown with a non-zero value here is not a measurement of the whole turn.")),
                ])
                .required(["requests", "inputTokens", "outputTokens", "cachedInputTokens"])
                .closed()),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
                when(
                    properties_only([
                        ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen"])),
                    ])
                    .required(["limitProvenance"]),
                    requires(["breakdown"]),
                )
                .describe("A metered token budget must be decomposable per request; a cumulative number with no breakdown is what made 203,688 unexplainable."),
            ])),
            ("dimWallClock", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("milliseconds")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("clock", object([
                    ("source", const_str("monotonic")),
                    ("approvalWaitMs", integer()
                    .min(0)),
                    ("suspendedMs", integer()
                    .min(0)),
                ])
                .required(["source", "approvalWaitMs", "suspendedMs"])
                .closed()),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
            ])),
            ("dimCost", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("micro_usd")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("costBasis", enum_strs(&["measured", "estimated", "unknown"])
                .typed(TypeName::String)),
                ("pricingRevision", string()
                .min_len(1)
                .max_len(128)),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
            ])),
            ("dimUserBudget", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("tokens")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("setAt", def_ref("timestamp")),
                ("setBy", enum_strs(&["user", "policy"])
                .typed(TypeName::String)),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
            ])),
            ("dimToolResources", object([
                ("observed", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("limit", one_of(vec![
                    number()
                    .min(0),
                    null_type(),
                ])),
                ("unit", const_str("operations")),
                ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen", "unmetered"])
                .typed(TypeName::String)),
                ("state", enum_strs(&["ok", "approaching", "exhausted", "unmetered"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("inflightOperations", integer()
                .min(0)),
                ("spilledOutputBytes", integer()
                .min(0)),
            ])
            .required(["observed", "limit", "unit", "limitProvenance", "state"])
            .closed()
            .and_all_of(vec![
                def_ref("dimensionProvenanceRules"),
            ])),
            // The budget numbers this build can actually measure, plus the dimensions it
            // cannot. `contracts/budget.md` §2 names eight; three are measured here, and
            // stating the gap is the point: a reader has to be able to tell "the cost
            // budget was fine" from "nobody ever measured cost".
            ("budgetMeasurement", object([
                ("turnId", def_ref("namespacedId")),
                ("scope", object([
                    ("meteringSince", def_ref("timestamp")),
                    ("source", const_str("durable_event_projection")
                    .describe("The counters are derived from durable events, so a restart recomputes them instead of resetting them.")),
                ])
                .required(["meteringSince", "source"])
                .closed()),
                ("trigger", object([
                    ("code", string()
                    .min_len(3)
                    .max_len(96)
                    .pattern("^[a-z][a-z0-9_]{2,95}$")),
                    ("dimension", enum_strs(&["tokens", "wall_clock", "model_requests", "effective_progress", "repeat_fingerprint", "consecutive_failures"])
                    .typed(TypeName::String)
                    .describe("The six dimensions this build meters (the spend ceilings plus the three shape ceilings of `contracts/budget.md` §2). `rounds` is absent on purpose: it is a diagnostic, never a trigger.")),
                    ("observed", number()
                    .min(0)),
                    ("limit", number()
                    .min(0)),
                    ("firedAt", def_ref("timestamp")),
                    ("detail", string()
                    .max_len(1024)),
                ])
                .required(["code", "dimension", "observed", "limit", "firedAt"])
                .closed()),
                ("measured", object([
                    ("tokens", object([
                        ("used", number()
                        .min(0)),
                        ("measured", number()
                        .min(0)),
                        ("estimated", number()
                        .min(0)
                        .describe("Charged as a labelled estimate for requests the provider did not report on. A gate can stay enforceable on it; it is never reported as measured.")),
                        ("budget", number()
                        .min(0)),
                        ("usageComplete", boolean()),
                        ("missingRequestIds", array_of(
                            def_ref("namespacedId"),
                        )
                        .describe("Requests whose latest attempt carried no provider report. A metered total with a non-empty list here is not a measurement of the whole turn.")),
                    ])
                    .required(["used", "measured", "estimated", "budget", "usageComplete", "missingRequestIds"])
                    .closed()),
                    ("wallClock", object([
                        ("usedMs", integer()
                        .min(0)),
                        ("budgetMs", one_of(vec![integer().min(0), null_type()])),
                        ("approvalWaitMs", integer()
                        .min(0)
                        .describe("Excluded from `usedMs`: waiting for a human is not the turn spending its budget.")),
                    ])
                    .required(["usedMs", "budgetMs", "approvalWaitMs"])
                    .closed()),
                    ("modelRequests", object([
                        ("used", integer()
                        .min(0)),
                        ("budget", one_of(vec![integer().min(0), null_type()])),
                    ])
                    .required(["used", "budget"])
                    .closed()),
                ("effectiveProgress", object([
                    ("stallSteps", integer()
                    .min(0)
                    .describe("Consecutive steps that produced no new evidence, state change or verification. A stall counter, not a success counter: ten useful reads of ten different files is 0 here (`contracts/budget.md` §3, fixture `S-TEN-ROUNDS-NOT-A-LIMIT`).")),
                    ("budget", integer()
                    .min(0)),
                    ("lastProgressAt", one_of(vec![
                        def_ref("timestamp"),
                        null_type()
                        .describe("Null means this turn has not produced effective progress at all yet."),
                    ])),
                ])
                .required(["stallSteps", "budget", "lastProgressAt"])
                .closed()),
                ("repeatFingerprint", object([
                    ("maxRepeats", integer()
                    .min(0)
                    .describe("The highest repeat count among read-only tool+arguments+result triples. Writes are never folded here (`contracts/budget.md` §4, rule B9): a repeated write is evidence of going in circles, and the stall counter is what records it.")),
                    ("budget", integer()
                    .min(0)),
                ])
                .required(["maxRepeats", "budget"])
                .closed()),
                ("consecutiveFailures", object([
                    ("max", integer()
                    .min(0)
                    .describe("The longest streak across the classes below. Per class, never one global counter: a permission denial and a rate limit in the same number would fire the budget on unrelated root causes.")),
                    ("budget", integer()
                    .min(0)),
                    ("byClass", array_of(
                        object([
                            ("class", enum_strs(&["provider_error", "tool_failure", "permission_denied", "verification_failure"])
                            .typed(TypeName::String)),
                            ("streak", integer()
                            .min(1)),
                        ])
                        .required(["class", "streak"])
                        .closed(),
                    )),
                ])
                .required(["max", "budget", "byClass"])
                .closed()),
                ])
                .required(["tokens", "wallClock", "modelRequests", "effectiveProgress", "repeatFingerprint", "consecutiveFailures"])
                .closed()),
                ("notMetered", array_of(
                    object([
                        ("dimension", enum_strs(&["cost", "user_budget", "tool_resources"])
                        .typed(TypeName::String)),
                        ("reason", string()
                        .min_len(1)
                        .max_len(256)),
                    ])
                    .required(["dimension", "reason"])
                    .closed(),
                )
                .describe("The dimensions this build does not meter, each with its reason. A missing dimension is the same lie as a zero one.")),
                ("rounds", integer()
                .min(1)),
                ("modelCalls", integer()
                .min(0)),
                ("toolExecutions", integer()
                .min(0)),
            ])
            .required(["turnId", "scope", "trigger", "measured", "notMetered", "rounds", "modelCalls", "toolExecutions"])
            .closed()),
            ("budgetPayload", object([
                ("turnId", def_ref("namespacedId")),
                ("scope", object([
                    ("meteringSince", def_ref("timestamp")),
                    ("revision", integer()
                    .min(1)),
                    ("source", const_str("durable_event_projection")
                    .describe("Budget counters are derived from durable events, so a restart recomputes them instead of resetting them.")),
                    ("restartCount", integer()
                    .min(0)),
                ])
                .required(["meteringSince", "revision", "source"])
                .closed()),
                ("rounds", object([
                    ("turnRounds", integer()
                    .min(1)),
                    ("productRoundCap", null_type()
                    .describe("Structural: the product has no round cap. There is no place to put 10 or 16 here, so 'ran out of rounds' cannot be expressed as a budget trigger.")),
                    ("isTerminalTrigger", const_bool(false)),
                ])
                .required(["turnRounds", "productRoundCap", "isTerminalTrigger"])
                .closed()),
                ("dimensions", object([
                    ("effective_progress", def_ref("dimEffectiveProgress")),
                    ("repeat_fingerprint", def_ref("dimRepeatFingerprint")),
                    ("consecutive_failures", def_ref("dimConsecutiveFailures")),
                    ("tokens", def_ref("dimTokens")),
                    ("wall_clock", def_ref("dimWallClock")),
                    ("cost", def_ref("dimCost")),
                    ("user_budget", def_ref("dimUserBudget")),
                    ("tool_resources", def_ref("dimToolResources")),
                ])
                .required(["effective_progress", "repeat_fingerprint", "consecutive_failures", "tokens", "wall_clock", "cost", "user_budget", "tool_resources"])
                .closed()),
                ("trigger", one_of(vec![
                    null_type(),
                    object([
                        ("dimension", enum_strs(&["effective_progress", "repeat_fingerprint", "consecutive_failures", "tokens", "wall_clock", "cost", "user_budget", "tool_resources"])
                        .typed(TypeName::String)
                        .describe("Only budget dimensions can trigger. 'rounds' is deliberately absent.")),
                        ("observed", number()
                        .min(0)),
                        ("limit", number()
                        .min(0)),
                        ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen"])
                        .typed(TypeName::String)),
                        ("firedAt", def_ref("timestamp")),
                        ("detail", string()
                        .max_len(1024)),
                    ])
                    .required(["dimension", "observed", "limit", "limitProvenance", "firedAt"])
                    .closed(),
                ])),
                ("wrapup", one_of(vec![
                    null_type(),
                    object([
                        ("bounded", const_bool(true)),
                        ("noNewToolCalls", const_bool(true)
                        .describe("Wrap-up is finalization only: no new tool calls are started after the trigger.")),
                        ("answerDropped", const_bool(false)
                        .describe("Budget exhaustion never swallows the answer that already exists.")),
                        ("preservedProgressRef", def_ref("blobRef")),
                        ("pendingItems", array_of(
                            string()
                            .max_len(512),
                        )),
                        ("finalizationAttempts", integer()
                        .min(0)
                        .max(3)),
                    ])
                    .required(["bounded", "noNewToolCalls", "answerDropped", "preservedProgressRef", "pendingItems", "finalizationAttempts"])
                    .closed(),
                ])),
                ("progress", object([
                    ("effectiveSteps", integer()
                    .min(0)),
                    ("stepsSinceLastProgress", integer()
                    .min(0)),
                    ("lastProgressAt", one_of(vec![
                        def_ref("timestamp"),
                        null_type(),
                    ])),
                    ("effectiveProgressKinds", array_of(
                        enum_strs(&["new_evidence", "state_change", "verification_passed", "file_digest_changed", "test_result_changed"])
                        .typed(TypeName::String),
                    )),
                ])
                .required(["effectiveSteps", "stepsSinceLastProgress", "lastProgressAt", "effectiveProgressKinds"])
                .closed()),
            ])
            .required(["turnId", "scope", "rounds", "dimensions", "trigger", "wrapup", "progress"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("trigger", object_bare()),
                    ])
                    .required(["trigger"]),
                    properties_only([
                        ("wrapup", object_bare()),
                    ]),
                )
                .describe("A snapshot without a trigger leaves wrapup null: there was nothing to wrap up."),
            ])),
            ("resumePayload", object([
                ("turnId", def_ref("namespacedId")),
                ("cause", enum_strs(&["restart_after_crash", "restart_clean", "manual_retry"])
                .typed(TypeName::String)),
                ("decision", enum_strs(&["settle_terminal_only", "await_new_submission"])
                .typed(TypeName::String)
                .describe("Recovery settles the interrupted turn honestly or waits for a new submission. It never resumes the loop by itself.")),
                ("modelCallsOnRecovery", const_int(0)),
                ("toolRerunsOnRecovery", const_int(0)),
                ("budgetCountersPreserved", const_bool(true)),
                ("counters", object([
                    ("tokensBeforeRestart", integer()
                    .min(0)),
                    ("tokensAfterRestart", integer()
                    .min(0)),
                    ("attemptsBeforeRestart", integer()
                    .min(0)
                    .max(1)),
                    ("attemptsAfterRestart", integer()
                    .min(0)
                    .max(1)),
                ])
                .required(["tokensBeforeRestart", "tokensAfterRestart", "attemptsBeforeRestart", "attemptsAfterRestart"])
                .closed()),
                ("newSubmissionRequired", const_bool(true)),
                ("settlement", one_of(vec![
                    null_type(),
                    object([
                        ("terminalState", def_ref("terminalState")),
                        ("reasonCodes", array_of(
                            def_ref("reasonCode"),
                        )
                        .min_items(1)),
                    ])
                    .required(["terminalState", "reasonCodes"])
                    .closed(),
                ])),
                ("resumeAllowedModelCall", const_bool(false)),
            ])
            .required(["turnId", "cause", "decision", "modelCallsOnRecovery", "toolRerunsOnRecovery", "budgetCountersPreserved", "counters", "newSubmissionRequired", "settlement", "resumeAllowedModelCall"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("decision", const_str("settle_terminal_only")),
                    ])
                    .required(["decision"]),
                    properties_only([
                        ("settlement", object_bare()),
                    ])
                    .required(["settlement"]),
                ),
            ])),
            ("undoPayload", object([
                ("undoRequestId", def_ref("namespacedId")),
                ("semantics", const_str("undo_as_fork")),
                ("targetTurnId", def_ref("namespacedId")),
                ("targetFirstSequence", integer()
                .min(2)
                .describe("Cannot be 1: forking before the branch's first event has no anchor. Undoing the branch's first turn is rejected with undo_anchor_absent instead of being faked.")),
                ("parentBranchId", def_ref("namespacedId")),
                ("forkedBranchId", def_ref("namespacedId")),
                ("forkedAtSequence", integer()
                .min(1)),
                ("newBranchFirstSequence", const_int(1)),
                ("deletedHistory", const_bool(false)),
                ("rerunTools", const_bool(false)),
                ("replayedModelCalls", const_bool(false)),
                ("externalEffectRollbackClaimed", const_bool(false)
                .describe("Undo rewrites conversation, not the world. A file written or an API called before the fork is not rolled back, and the record may not claim it was.")),
                ("newSubmissionRequired", const_bool(true)),
                ("quiescenceGate", object([
                    ("targetTurnTerminal", const_bool(true)),
                    ("executionQuiescent", const_bool(true)),
                    ("pendingApprovals", const_int(0)),
                ])
                .required(["targetTurnTerminal", "executionQuiescent", "pendingApprovals"])
                .closed()),
                ("sideEffectBasis", object([
                    ("listedOperations", array_of(
                        object([
                            ("operationId", def_ref("namespacedId")),
                            ("effectClass", def_ref("toolEffectClass")),
                            ("effectSummary", string()
                            .min_len(1)
                            .max_len(512)),
                            ("irreversible", boolean()),
                        ])
                        .required(["operationId", "effectClass", "effectSummary", "irreversible"])
                        .closed(),
                    )),
                    ("irreversibleEffects", integer()
                    .min(0)),
                    ("acknowledgedBy", enum_strs(&["user", "not_required"])
                    .typed(TypeName::String)),
                    ("disclaimerShown", boolean()),
                ])
                .required(["listedOperations", "irreversibleEffects", "acknowledgedBy", "disclaimerShown"])
                .closed()),
                ("capabilityProbe", object([
                    ("probeId", def_ref("namespacedId")),
                    ("probeDigest", def_ref("digest")),
                    ("passed", const_bool(true)),
                ])
                .required(["probeId", "probeDigest", "passed"])
                .closed()),
            ])
            .required(["undoRequestId", "semantics", "targetTurnId", "targetFirstSequence", "parentBranchId", "forkedBranchId", "forkedAtSequence", "newBranchFirstSequence", "quiescenceGate", "sideEffectBasis", "capabilityProbe", "deletedHistory", "rerunTools", "replayedModelCalls", "externalEffectRollbackClaimed", "newSubmissionRequired"])
            .closed()),
            ("undoCapabilityPayload", object([
                ("source", const_str("capability_probe")
                .describe("The flag is read from an executable probe whose result is recorded, not hardcoded per build or per marketing decision.")),
                ("probe", object([
                    ("probeId", def_ref("namespacedId")),
                    ("probeDigest", def_ref("digest")),
                    ("passed", boolean()),
                    ("checkedAt", def_ref("timestamp")),
                ])
                .required(["probeId", "probeDigest", "passed", "checkedAt"])
                .closed()),
                ("enabled", boolean()),
                ("uiEntryPoints", array_of(
                    enum_strs(&["session_row_menu", "chat_toolbar", "keyboard_shortcut"])
                    .typed(TypeName::String),
                )
                .unique()),
                ("cliSubcommandPresent", boolean()),
            ])
            .required(["source", "probe", "enabled", "uiEntryPoints", "cliSubcommandPresent"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("enabled", const_bool(false)),
                    ])
                    .required(["enabled"]),
                    properties_only([
                        ("uiEntryPoints", Node::default()
                        .max_items(0)),
                        ("cliSubcommandPresent", const_bool(false)),
                        ("probe", properties_only([
                            ("passed", const_bool(false)),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("enabled", const_bool(true)),
                    ])
                    .required(["enabled"]),
                    properties_only([
                        ("uiEntryPoints", Node::default()
                        .min_items(1)),
                        ("cliSubcommandPresent", const_bool(true)),
                        ("probe", properties_only([
                            ("passed", const_bool(true)),
                        ])),
                    ]),
                ),
            ])),
            ("dimensionProvenanceRules", all_of(vec![
                when(
                    properties_only([
                        ("limitProvenance", const_str("unmetered")),
                    ])
                    .required(["limitProvenance"]),
                    properties_only([
                        ("limit", null_type()),
                        ("state", const_str("unmetered")),
                    ]),
                ),
                when(
                    properties_only([
                        ("limitProvenance", enum_strs(&["product_default", "user_setting", "policy_frozen"])),
                    ])
                    .required(["limitProvenance"]),
                    properties_only([
                        ("limit", number()
                        .min(0)),
                    ])
                    .required(["limit"]),
                ),
                when(
                    properties_only([
                        ("limitProvenance", const_str("user_setting")),
                    ])
                    .required(["limitProvenance"]),
                    requires(["revision"]),
                ),
            ])),
        ],
    )
}
