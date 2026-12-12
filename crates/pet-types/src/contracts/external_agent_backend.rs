//! `external-agent-backend.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/external-agent-backend.schema.json (frozen by G1-10).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/external-agent-backend.schema.json",
        "G1-6 External Agent Backend boundary: three chains, read-only projection, capability provenance",
        object([
                    ("schemaVersion", const_str("g1-6-external-backend-v1")),
                    ("backend", def_ref("backendDescriptor")),
                    ("chain", def_ref("chainDescriptor")),
                    ("externalRef", def_ref("externalRef")),
                    ("projection", def_ref("projectionRecord")),
                    ("projectionAttach", def_ref("projectionAttach")),
                    ("dispatch", def_ref("dispatchRecord")),
                    ("desktopCapabilityProvenance", def_ref("desktopCapabilityProvenance")),
                    ("cancel", def_ref("cancelCommand")),
                    ("cancelAck", def_ref("cancelAck")),
                    ("availability", def_ref("availability")),
                    ("evidenceRef", def_ref("evidenceRef")),
                ])
                .required(["schemaVersion", "backend", "chain"])
                .closed()
                .describe("Wire shapes for the three DSH chains defined in external-agent-backend.md. Identity primitives are the same namespaced ID / digest / timestamp forms as identity.schema.json and events.schema.json; this file adds the external-backend records those two do not own. The desktop capability exchange itself is owned by G1-4 (tool.schema.json#/$defs/desktopCapabilityExchange) and is referenced here, not redefined: this file adds only the external-source provenance around it. Presence of a shape here is a contract, never a statement that a product implementation exists.")
        ,
        {
            let mut defs = vec![
            ("namespacedId", string()
            .min_len(3)
            .max_len(256)
            .pattern("^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")),
            ("digest", string()
            .pattern("^sha256:[0-9a-f]{64}$")),
            ("timestamp", string()
            .format("date-time")),
            ("backendKind", enum_strs(&["local-harness", "external-dsh", "external-other"])
            .typed(TypeName::String)
            .describe("local-harness owns the local chains; external-* are optional adapters that must be removable.")),
            ("chainId", enum_strs(&["local-command", "external-dispatch", "desktop-capability"])
            .typed(TypeName::String)
            .describe("local-command: UI/CLI to Harness. external-dispatch: pet-dsh adapter to the external DSH product. desktop-capability: DSH pet_control to the petcore restricted desktop port.")),
            ("sessionNamespace", enum_strs(&["harness-local", "dsh-external", "capability-scoped"])
            .typed(TypeName::String)
            .describe("Which owner mints session IDs for this chain. A chain never mints IDs in another chain's namespace.")),
            ("permissionOwner", enum_strs(&["harness", "dsh", "petcore-local"])
            .typed(TypeName::String)
            .describe("harness: local permission service. dsh: the external product's own approval system. petcore-local: the petcore desktop port decides desktop capability for its own surface.")),
            ("cancelDirection", enum_strs(&["client-to-harness", "adapter-to-dsh", "local-revoke-capability", "none-from-external"])
            .typed(TypeName::String)
            .describe("Only the direction listed is wired. Reverse directions are contract violations, not unsupported features.")),
            ("reasonCode", enum_strs(&["backend_unavailable", "backend_removed", "backend_handshake_failed", "backend_token_rejected", "backend_loopback_violation", "projection_cursor_instance_mismatch", "projection_cursor_stale", "projection_instance_changed", "projection_source_gone", "projection_writeback_attempt", "projection_merged_into_authoritative_rejected", "external_history_merge_rejected", "external_id_collision", "external_turn_id_absent", "cancel_scope_unsupported", "cancel_direction_forbidden", "cancel_ack_not_stillness", "external_outcome_unknown", "approval_ownership_violation", "desktop_action_unauthorized", "desktop_action_model_claim_ignored", "desktop_action_grant_revoked", "desktop_action_rate_limited", "desktop_action_capability_absent", "desktop_action_command_file_not_authorized", "dispatch_output_not_evidenced", "dispatch_timeout", "dispatch_adapter_absent"])
            .typed(TypeName::String)
            .describe("Reason codes owned by this contract. Desktop permission decisions, mismatch classes and terminal reasons stay in the contracts that own them (permission.md decisionReason / mismatchClass, turn-lifecycle.md terminal reasons); this enum must not grow a parallel vocabulary for those.")),
            ("backendDescriptor", object([
                ("backendId", def_ref("namespacedId")),
                ("kind", def_ref("backendKind")),
                ("displayName", string()
                .min_len(1)
                .max_len(120)),
                ("ownership", object([
                    ("sessions", def_ref("permissionOwner")),
                    ("permissions", def_ref("permissionOwner")),
                    ("execution", def_ref("permissionOwner")),
                    ("history", def_ref("permissionOwner")),
                ])
                .required(["sessions", "permissions", "execution", "history"])
                .closed()
                .describe("For local-harness all four are harness. For external-dsh all four are dsh: the external product keeps its own history, and the local side keeps only a projection.")),
                ("lifecycle", enum_strs(&["on-demand", "always-on", "not-installed"])
                .typed(TypeName::String)
                .describe("External DSH is on-demand and never a prerequisite of the local chains.")),
                ("presence", def_ref("presence")),
                ("hardDependency", const_bool(false)
                .describe("A removable adapter is expressed as hardDependency=false. true would make local chains fail when the backend is absent.")),
                ("approvalAuthority", enum_strs(&["own-domain-only", "none"])
                .typed(TypeName::String)
                .describe("external-* backends are own-domain-only: they never decide a Harness permission.")),
            ])
            .required(["backendId", "kind", "ownership", "lifecycle", "presence", "hardDependency"])
            .closed()),
            ("presence", enum_strs(&["available", "unavailable", "stale", "removed"])
            .typed(TypeName::String)),
            ("chainDescriptor", object([
                ("chainId", def_ref("chainId")),
                ("listener", def_ref("party")),
                ("caller", def_ref("party")),
                ("sessionNamespace", def_ref("sessionNamespace")),
                ("permissionOwner", def_ref("permissionOwner")),
                ("cancelDirection", def_ref("cancelDirection")),
                ("forbiddenDirections", array_of(
                    string()
                    .min_len(1)
                    .max_len(200),
                )
                .min_items(1)),
            ])
            .required(["chainId", "listener", "caller", "sessionNamespace", "permissionOwner", "cancelDirection"])
            .closed()
            .describe("chainId names the chain and is not one of its rows. Beyond chainId there are exactly five semantic rows: who listens, who calls, whose session namespace, whose permission, which way cancel flows. All five are mandatory; an omitted row means the chain is unspecified and cannot be implemented.")),
            ("party", object([
                ("component", string()
                .min_len(1)
                .max_len(120)),
                ("endpoint", string()
                .min_len(1)
                .max_len(240)),
            ])
            .required(["component", "endpoint"])
            .closed()),
            ("externalRef", object([
                ("backendId", def_ref("namespacedId")),
                ("instanceId", def_ref("namespacedId")
                .describe("External instance identity (DSH boot id). A change invalidates every cursor minted under the previous value.")),
                ("sessionId", def_ref("namespacedId")),
                ("turnId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])),
            ])
            .required(["backendId", "instanceId", "sessionId", "turnId"])
            .closed()
            .describe("Provenance tuple for anything that names an external entity. backend/instance/session/turn are all present; turnId is explicit null when the external product has not reported a turn identity, never silently omitted. This tuple carries identity only: a cursor is always expressed by the record that owns a position (projectionRecord.cursor, projectionAttach.requestedCursor), so there is exactly one cursor per record and no second copy to disagree with.")),
            ("cursor", object([
                ("instanceId", def_ref("namespacedId")),
                ("seq", integer()
                .min(0)),
            ])
            .required(["instanceId", "seq"])
            .closed()
            .describe("Monotonic external sequence under one instance. Comparing seq across instances is meaningless.")),
            ("projectionRecord", object([
                ("recordId", def_ref("namespacedId")),
                ("externalRef", def_ref("externalRef")),
                ("cursor", def_ref("cursor")),
                ("bodyKind", enum_strs(&["user_intent", "assistant_text", "tool_call", "tool_result", "approval_request", "approval_resolved", "status", "instance_boot"])
                .typed(TypeName::String)),
                ("body", string()
                .max_len(24000)),
                ("redacted", boolean()),
                ("contentDigest", def_ref("digest")),
                ("authoritative", const_bool(false)
                .describe("A projection record is authoritative for nothing. Making it true is the boundary violation this contract exists to prevent.")),
                ("writeBackAllowed", const_bool(false)
                .describe("No path writes projection content, deletions, or edits back to the external product.")),
                ("mergeIntoLocalAuthoritative", const_bool(false)
                .describe("External history is never imported into the Harness authoritative session store.")),
                ("observedAt", def_ref("timestamp")),
                ("evidenceRef", def_ref("evidenceRef")),
            ])
            .required(["recordId", "externalRef", "cursor", "bodyKind", "authoritative", "writeBackAllowed", "mergeIntoLocalAuthoritative", "observedAt"])
            .closed()
            .describe("One read-only mirrored observation of external state. It is stored outside the authoritative session tables and never becomes the source of truth. Its own cursor is the only position it has: cursor.instanceId must equal externalRef.instanceId (rule R1, reason projection_cursor_instance_mismatch), so a row cannot claim a session in one instance and a sequence in another.")),
            ("projectionAttach", object([
                ("backendId", def_ref("namespacedId")),
                ("requestedCursor", def_ref("cursor")),
                ("decision", enum_strs(&["resume", "reset_instance_changed", "reset_cursor_stale", "stale_source_gone"])
                .typed(TypeName::String)),
                ("resumedFromSeq", integer()
                .min(0)),
                ("reason", def_ref("reasonCode")),
            ])
            .required(["backendId", "requestedCursor", "decision"])
            .closed()),
            ("dispatchRecord", object([
                ("operationId", def_ref("namespacedId")),
                ("backendId", def_ref("namespacedId")),
                ("externalRef", def_ref("externalRef")),
                ("sideEffectScope", const_str("system")),
                ("concurrencySafe", const_bool(false)),
                ("timeoutMs", integer()
                .min(1000)
                .max(3600000)),
                ("nonInteractive", const_bool(true)
                .describe("Dispatch is non-interactive deny semantics: it never waits on a human prompt and never converts a timeout into an approval.")),
                ("evidenceRef", def_ref("evidenceRef")),
                ("startedAt", def_ref("timestamp")),
                ("terminal", enum_strs(&["completed", "failed", "timed_out", "outcome_unknown", "cancelled_before_start", "unavailable"])
                .typed(TypeName::String)),
                ("terminalAt", def_ref("timestamp")),
                ("reason", def_ref("reasonCode")),
                ("ownershipEvidence", array_of(
                    enum_strs(&["supervised_handle", "job_object", "process_creation_time", "operation_id"])
                    .typed(TypeName::String),
                )
                .min_items(1)
                .describe("Orphan sweeping decides ownership from these. A command-line match is diagnosis only and must never appear here.")),
            ])
            .required(["operationId", "backendId", "sideEffectScope", "concurrencySafe", "timeoutMs", "evidenceRef", "startedAt", "terminal"])
            .closed()
            .describe("A local Harness tool operation whose side effects land in the external product. The operation identity is local; the external backend is referenced, not adopted as the operation's namespace.")),
            ("evidenceRef", object([
                ("path", string()
                .min_len(1)
                .max_len(400)
                .describe("Workspace-relative evidence file. Output that never landed on disk is not evidence.")),
                ("digest", def_ref("digest")),
                ("bytes", integer()
                .min(0)),
            ])
            .required(["path", "digest", "bytes"])
            .closed()),
            ("desktopCapabilityProvenance", object([
                ("exchangeId", def_ref("namespacedId")),
                ("sourceKind", enum_strs(&["dsh_tool_call", "dsh_slash_command", "legacy_command_file"])
                .typed(TypeName::String)
                .describe("dsh_tool_call / dsh_slash_command are authenticated callers of the port. legacy_command_file is the pre-port JSONL drop channel, which carries no caller identity and therefore cannot authorize anything.")),
                ("capabilityId", enum_strs(&["pet_action", "bubble", "screenshot", "ocr", "window_read", "input_inject", "clipboard_read", "clipboard_write", "drag_drop", "gui_takeover"])
                .typed(TypeName::String)
                .describe("Same closed set as tool.schema.json#/$defs/desktopCapabilityExchange. Per-id authorization policy stays in G1-4 D11/D12/D16.")),
                ("externalRef", def_ref("externalRef")),
                ("toolCallId", string()
                .min_len(1)
                .max_len(200)),
                ("exchange", def_ref("desktopCapabilityExchange")),
                ("observedLine", object([
                    ("ts", number()),
                    ("agent", string()),
                    ("event", const_str("pet/command")),
                    ("cmd", string()),
                    ("inst", string()),
                    ("text", string()),
                ])
                .describe("The raw JSONL line as found in the legacy drop channel. It proves an observation happened; it proves nothing about who asked.")),
            ])
            .required(["exchangeId", "sourceKind", "capabilityId", "externalRef"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("sourceKind", const_str("legacy_command_file")),
                    ])
                    .required(["sourceKind"]),
                    requires(["observedLine"])
                    .and_not(
                        requires(["exchange"]),
                    ),
                )
                .or_else(
                    requires(["exchange"]),
                ),
            ])
            .describe("External-source wrapper around one DesktopCapability exchange. The exchange itself (capability ids, authorization fields, dispatch thread assertions, response statuses) is owned by G1-4 and referenced, not redefined. This record answers only: which external backend asked, under which instance/session/turn/tool call, and through which channel.")),
            ("cancelCommand", object([
                ("commandId", def_ref("namespacedId")),
                ("direction", def_ref("cancelDirection")),
                ("targetBackendId", def_ref("namespacedId")),
                ("scope", def_ref("cancelScope")),
                ("reason", enum_strs(&["user-stop", "parent-turn-cancelled", "owner-shutdown", "system-timeout", "budget"])
                .typed(TypeName::String)),
                ("issuedAt", def_ref("timestamp")),
            ])
            .required(["commandId", "direction", "targetBackendId", "scope", "reason"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("direction", const_str("client-to-harness")),
                    ])
                    .required(["direction"]),
                    properties_only([
                        ("scope", properties_only([
                            ("kind", enum_strs(&["turn"])),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("direction", const_str("adapter-to-dsh")),
                    ])
                    .required(["direction"]),
                    properties_only([
                        ("scope", properties_only([
                            ("kind", enum_strs(&["turn", "lane", "operation"])),
                        ])),
                    ]),
                ),
                when(
                    properties_only([
                        ("direction", const_str("local-revoke-capability")),
                    ])
                    .required(["direction"]),
                    properties_only([
                        ("scope", properties_only([
                            ("kind", const_str("grant")),
                        ])),
                    ]),
                ),
            ])
            .describe("A cancel travels only in its chain's direction and only against a target class that chain owns: client-to-harness may only name a local turn, adapter-to-dsh a named DSH turn/lane/operation, local-revoke-capability only a grant. none-from-external exists to record a refused reverse attempt, so its scope is unconstrained.")),
            ("cancelScope", object([
                ("kind", enum_strs(&["turn", "operation", "lane", "grant"])
                .typed(TypeName::String)),
                ("sessionId", def_ref("namespacedId")),
                ("turnId", def_ref("namespacedId")),
                ("operationId", def_ref("namespacedId")),
                ("grantId", def_ref("namespacedId")),
            ])
            .required(["kind"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("kind", const_str("turn")),
                    ])
                    .required(["kind"]),
                    requires(["sessionId", "turnId"])
                    .and_not(
                        any_of(vec![
                            requires(["operationId"]),
                            requires(["grantId"]),
                        ]),
                    ),
                ),
                when(
                    properties_only([
                        ("kind", const_str("lane")),
                    ])
                    .required(["kind"]),
                    requires(["sessionId"])
                    .and_not(
                        any_of(vec![
                            requires(["turnId"]),
                            requires(["operationId"]),
                            requires(["grantId"]),
                        ]),
                    ),
                ),
                when(
                    properties_only([
                        ("kind", const_str("operation")),
                    ])
                    .required(["kind"]),
                    requires(["operationId"])
                    .and_not(
                        any_of(vec![
                            requires(["turnId"]),
                            requires(["grantId"]),
                        ]),
                    ),
                ),
                when(
                    properties_only([
                        ("kind", const_str("grant")),
                    ])
                    .required(["kind"]),
                    requires(["grantId"])
                    .and_not(
                        any_of(vec![
                            requires(["sessionId"]),
                            requires(["turnId"]),
                            requires(["operationId"]),
                        ]),
                    ),
                ),
            ])
            .describe("A cancel names exactly one target class, or it does not parse. Target naming is structural, not advice: turn needs sessionId+turnId, lane needs sessionId, operation needs operationId, grant needs grantId, and the ids of the other classes are forbidden so a command can never name two targets at once. A scope without its target is unrepresentable, which is the defect this contract forbids; cancel_scope_unsupported is reserved for a named target the caller may not act on.")),
            ("cancelAck", object([
                ("commandId", def_ref("namespacedId")),
                ("acked", boolean()),
                ("ackKind", enum_strs(&["accepted", "rejected_stale", "unsupported_scope", "transport_lost"])
                .typed(TypeName::String)),
                ("terminalEffect", enum_strs(&["local_turn_terminal", "external_cancel_claimed", "external_state_unknown", "grant_revoked_future_only"])
                .typed(TypeName::String)),
                ("reason", def_ref("reasonCode")),
                ("ackedAt", def_ref("timestamp")),
            ])
            .required(["commandId", "acked", "ackKind", "terminalEffect"])
            .closed()
            .describe("An acknowledgement is a protocol receipt, not proof that external execution stopped.")),
            ("availability", object([
                ("backendId", def_ref("namespacedId")),
                ("presence", def_ref("presence")),
                ("localChainsAffected", const_bool(false)
                .describe("Removing or losing the external backend must not degrade local session, permission, or execution chains.")),
                ("localSessionMutated", const_bool(false)),
                ("projectionRetained", boolean()),
                ("projectionMarkedStale", boolean()
                .describe("A retained projection whose source is gone is marked stale; it is never silently refreshed from another source and never promoted to authoritative.")),
                ("reason", def_ref("reasonCode")),
                ("observedAt", def_ref("timestamp")),
            ])
            .required(["backendId", "presence", "localChainsAffected", "localSessionMutated", "projectionRetained", "projectionMarkedStale"])
            .closed()),
            ];
            // `tool.schema.json`'s definitions, inlined so this document is self-contained.
            //
            // A `$ref` to another file cannot be resolved by a plain JSON Schema validator (it
            // reports `Unretrievable` rather than fetching), so the one cross-file reference
            // this file carried since G1-4 made it a document only a networked validator could
            // check — and nothing had ever validated it, which is why nobody noticed. The
            // three names the two tables share (`namespacedId`, `digest`, `timestamp`) are
            // byte-identical definitions, so the local copy wins and the inlined
            // `desktopCapabilityExchange` — whose only reference is `#/$defs/timestamp` —
            // resolves correctly inside the merged table.
            for (name, node) in crate::contracts::tool::build().defs.unwrap_or_default() {
                let name: &'static str = Box::leak(name.into_boxed_str());
                if defs.iter().all(|(existing, _)| *existing != name) {
                    defs.push((name, node));
                }
            }
            defs
        },
    )
}
