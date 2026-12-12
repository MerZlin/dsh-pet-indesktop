//! `config.schema.json` — the configuration service's wire shapes.
//!
//! Source of truth for what a settings client may rely on. The declaration below is
//! the single source: `contracts/config.schema.json` and the Python typed stub are
//! generated from it by `cargo run -p xtask -- generate`, and `xtask check` fails on a
//! hand edit of either.
//!
//! Why this contract exists at all: the five methods (`config.schema`, `config.get`,
//! `config.validate`, `config.patch`, `runtime.describe`) were in the ipc/1 method
//! catalog from the day the service landed, but "the method name is in the directory"
//! says nothing about the reply. A panel that reads `reply["revision"]` and gets
//! `null` because somebody renamed it is the defect class this pins: every fixture in
//! `contracts/fixtures/config/` is a **captured** reply from a real `pet-harness serve`
//! (see `evidence/45/H0-W14-CONFIG-WIRE-2026-11-16.md` §2), so the shapes here are the
//! shapes the binary really answers, not the shapes a document thought up.
//!
//! Shape only. Two obligations stay rule-level and are exercised by the fixtures plus
//! the product-side clients: `config.patch` answers a lost compare-and-swap as a normal
//! result (`kind: config.patch.conflict`), never as an error, and a backend that does
//! not serve configuration answers all five with `-32601` + `implementedIn` instead of
//! fabricating a document.
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/config.schema.json",
        "G2-1 configuration service replies (config.* / runtime.describe)",
        one_of(vec![
            def_ref("schemaReply"),
            def_ref("getPresent"),
            def_ref("getAbsent"),
            def_ref("validateReply"),
            def_ref("patchCommitted"),
            def_ref("patchConflict"),
            def_ref("runtimeDescribe"),
        ])
        .describe(
            "The closed union of replies the configuration service returns. The \
             branches are discriminated by `kind` (and, for config.get, also by \
             `present`), so exactly one branch matches a well-formed reply. \
             `config.patch` has two result shapes and deliberately no error shape for \
             a lost compare-and-swap: losing the race is an answer the panel shows next \
             to the user's draft, not a protocol failure.",
        ),
        vec![
            (
                "namespace",
                string_enum(&["harness.connections", "harness.execution"])
                    .describe(
                        "The two configuration namespaces this build serves. A document is \
                         one user's stated settings for one domain, not a turn fact: the \
                         authoritative record of what happened is still the store's event \
                         log.",
                    ),
            ),
            (
                "revision",
                integer().min(0).describe(
                    "Monotonic document revision. 0 means \"nothing saved yet\" and is \
                     also what `config.get` answers for an absent document, which is why \
                     `present` exists: a panel that gets `{}` back cannot tell \"never \
                     configured\" from \"configured blank\".",
                ),
            ),
            (
                "mutationId",
                string()
                    .min_len(3)
                    .max_len(128)
                    .pattern("^[A-Za-z0-9][A-Za-z0-9:._-]{2,127}$")
                    .describe(
                        "The caller's identity for one save. A lost receipt is answered from \
                         the ledger by this id (`replayed: true`), so a retry must reuse it; \
                         a new id is a new save.",
                    ),
            ),
            (
                "execTier",
                string_enum(&["read-only", "workspace", "host-auto"]).describe(
                    "The three execution tiers, spelled exactly as `pet_permission::ExecTier` \
                     spells them: `as_str` is the same strings, so the panel, the prompt and \
                     the permission layer say one word.",
                ),
            ),
            (
                "approvalMode",
                string_enum(&["ask", "allow", "deny"]).describe(
                    "The approval mode the operator *saved*. The mode a running process \
                     really applies is the launch fact, reported by \
                     `runtime.describe.permissionMode`; `runtime.describe.approvalMode` \
                     repeats this saved value so the two can be compared side by side.",
                ),
            ),
            (
                "activation",
                string_enum(&["applied", "next_turn", "restart_required"]).describe(
                    "When a committed save takes effect. A narrowing save is `applied` \
                     immediately (`revokeImmediate`), because a running turn that keeps a \
                     permission the user just revoked is the defect the service exists to \
                     prevent; a widening save waits for the next turn.",
                ),
            ),
            (
                "configDocument",
                object_bare().describe(
                    "One namespace's document. Deliberately open: the namespace decides its \
                     own keys (a connection catalogue and an execution policy share no \
                     fields), and the field catalogue a panel draws its controls from is \
                     `schemaReply.namespaces[].fields`, not this shape.",
                ),
            ),
            (
                "validationError",
                object([
                    ("path", string().max_len(256)),
                    (
                        "code",
                        string()
                            .min_len(1)
                            .max_len(64)
                            .pattern("^[a-z][a-z0-9_]*$")
                            .describe(
                                "Machine code (`missing`, `enum`, `type`, `unknown_key`, …). \
                                 The panel groups by it; the message is what a human reads.",
                            ),
                    ),
                    ("message", string().min_len(1).max_len(1024)),
                ])
                .required(["path", "code", "message"])
                .closed(),
            ),
            (
                "fieldDifference",
                object([
                    ("path", string().min_len(1).max_len(256)),
                    ("draft", bool_schema(true)),
                    ("current", bool_schema(true)),
                ])
                .required(["path", "draft", "current"])
                .closed()
                .describe(
                    "One field where the caller's draft and the winning document disagree. \
                     The values are shown, not merged: a conflict is the user's decision.",
                ),
            ),
            (
                "schemaField",
                object([
                    ("path", string().min_len(1).max_len(256)),
                    ("title", string().min_len(1).max_len(128)),
                    (
                        "kind",
                        string_enum(&["string", "enum", "integer", "boolean", "list", "object"]),
                    ),
                    (
                        "disclosure",
                        string_enum(&["primary", "advanced"]).describe(
                            "`primary` belongs on the first screen; `advanced` is folded but \
                             searchable — the aliases below are what makes it findable.",
                        ),
                    ),
                    ("searchAliases", array_of(string().min_len(1).max_len(64))),
                ])
                .required(["path", "title", "kind", "disclosure"])
                .closed(),
            ),
            (
                "schemaNamespace",
                object([
                    ("id", def_ref("namespace")),
                    ("title", string().min_len(1).max_len(128)),
                    ("description", string().max_len(1024)),
                    ("fields", array_of(def_ref("schemaField"))),
                ])
                .required(["id", "title", "fields"])
                .closed(),
            ),
            (
                "schemaReply",
                object([
                    ("kind", const_str("config.schema")),
                    ("schemaVersion", const_str("pet-config-v1")),
                    ("migrationVersion", string().min_len(1).max_len(64)),
                    (
                        "protocols",
                        array_of(string().min_len(1).max_len(64)).describe(
                            "The protocols this build can really encode, first item = the \
                             default. A protocol absent here cannot be saved *or* probed, which \
                             is why the product's probe table and this list must agree.",
                        ),
                    ),
                    ("activationValues", array_of(def_ref("activation"))),
                    ("execTiers", array_of(def_ref("execTier"))),
                    ("approvalModes", array_of(def_ref("approvalMode"))),
                    (
                        "restartOnlyPaths",
                        array_of(string().min_len(1).max_len(256)).describe(
                            "Fields whose change only takes effect after a restart. A save \
                             that touches one answers `restart_required` even when the \
                             process is idle.",
                        ),
                    ),
                    ("namespaces", array_of(def_ref("schemaNamespace")).min_items(1)),
                ])
                .required([
                    "kind",
                    "schemaVersion",
                    "migrationVersion",
                    "protocols",
                    "activationValues",
                    "execTiers",
                    "approvalModes",
                    "restartOnlyPaths",
                    "namespaces",
                ])
                .closed(),
            ),
            (
                "getPresent",
                object([
                    ("kind", const_str("config.get")),
                    ("namespace", def_ref("namespace")),
                    ("present", const_bool(true)),
                    ("revision", def_ref("revision").min(1)),
                    (
                        "updatedAt",
                        string()
                            .min_len(20)
                            .max_len(40)
                            .format("date-time")
                            .describe("When this revision was committed (server clock, UTC)."),
                    ),
                    ("document", def_ref("configDocument")),
                ])
                .required(["kind", "namespace", "present", "revision", "document"])
                .closed(),
            ),
            (
                "getAbsent",
                object([
                    ("kind", const_str("config.get")),
                    ("namespace", def_ref("namespace")),
                    ("present", const_bool(false)),
                    ("revision", const_int(0)),
                    (
                        "document",
                        null_type().describe(
                            "Absent, not empty. `null` here is what lets a panel show \"还没配过\" \
                             instead of drawing a document of defaults nobody chose.",
                        ),
                    ),
                ])
                .required(["kind", "namespace", "present", "revision", "document"])
                .closed(),
            ),
            (
                "validateReply",
                object([
                    ("kind", const_str("config.validate")),
                    ("valid", boolean()),
                    ("errors", array_of(def_ref("validationError"))),
                ])
                .required(["kind", "valid", "errors"])
                .closed()
                .and_all_of(vec![
                    // The two halves are one fact: `valid` is exactly "errors is empty".
                    when(
                        properties_only([("valid", const_bool(true))]).required(["valid"]),
                        properties_only([("errors", array_of(def_ref("validationError")).max_items(0))]),
                    ),
                    when(
                        properties_only([("valid", const_bool(false))]).required(["valid"]),
                        properties_only([("errors", array_of(def_ref("validationError")).min_items(1))]),
                    ),
                ]),
            ),
            (
                "patchCommitted",
                object([
                    ("kind", const_str("config.patch")),
                    ("namespace", def_ref("namespace")),
                    ("mutationId", def_ref("mutationId")),
                    ("revision", def_ref("revision").min(1)),
                    (
                        "policyRevision",
                        def_ref("revision").describe(
                            "The permission generation this save produced. It moves with the \
                             document revision, and an approval granted under an older one no \
                             longer authorizes a side effect.",
                        ),
                    ),
                    ("activation", def_ref("activation")),
                    (
                        "replayed",
                        boolean().describe(
                            "True when this reply is the recorded outcome of an earlier save \
                             with the same mutationId. A panel must show it as \"the receipt \
                             came back\", never as a second write.",
                        ),
                    ),
                    (
                        "revokeImmediate",
                        boolean().describe(
                            "True when the save took something away and therefore applies to a \
                             turn that is already running.",
                        ),
                    ),
                    ("document", def_ref("configDocument")),
                ])
                .required([
                    "kind",
                    "namespace",
                    "mutationId",
                    "revision",
                    "policyRevision",
                    "activation",
                    "replayed",
                    "revokeImmediate",
                    "document",
                ])
                .closed(),
            ),
            (
                "patchConflict",
                object([
                    ("kind", const_str("config.patch.conflict")),
                    ("namespace", def_ref("namespace")),
                    ("currentRevision", def_ref("revision")),
                    (
                        "differences",
                        array_of(def_ref("fieldDifference")).describe(
                            "Where the draft and the winner disagree. Empty is possible and \
                             meaningful: two writers saved the same value, so the loser's draft \
                             already holds — the revision still moved, and the loser must \
                             re-read before its next save.",
                        ),
                    ),
                    ("currentDocument", def_ref("configDocument")),
                    (
                        "draft",
                        def_ref("configDocument").describe(
                            "The caller's own candidate, echoed back. The server did not write \
                             it, and a panel keeps it on screen next to `currentDocument`.",
                        ),
                    ),
                ])
                .required([
                    "kind",
                    "namespace",
                    "currentRevision",
                    "differences",
                    "currentDocument",
                    "draft",
                ])
                .closed(),
            ),
            (
                "runtimeDescribe",
                object([
                    ("kind", const_str("runtime.describe")),
                    ("schemaVersion", string().min_len(1).max_len(64)),
                    (
                        "digest",
                        string().pattern("^sha256:[0-9a-f]{64}$").describe(
                            "Canonical digest of the snapshot. The same digest is what the \
                             loop records next to every model request it makes under this \
                             snapshot, so \"which snapshot was this request made under\" is a \
                             recorded fact rather than a re-derivation.",
                        ),
                    ),
                    ("configRevision", def_ref("revision")),
                    ("connectionsRevision", def_ref("revision")),
                    ("policyRevision", def_ref("revision")),
                    ("registryRevision", string().min_len(1).max_len(256)),
                    ("providerId", one_of(vec![string().min_len(1).max_len(256), null_type()])),
                    ("modelId", one_of(vec![string().min_len(1).max_len(256), null_type()])),
                    ("protocol", one_of(vec![string().min_len(1).max_len(64), null_type()])),
                    (
                        "authMode",
                        one_of(vec![
                            string_enum(&["bearer", "none"]),
                            null_type(),
                        ])
                        .describe(
                            "The mode this process's own provider was built with (`--auth-mode`), \
                             in the spelling the connection document uses. `null` is a launch that \
                             assembled no provider at all (a scripted turn): it sends no request, \
                             so it states no credential mode for a document to contradict.",
                        ),
                    ),
                    (
                        "authModeAgreesWithConfiguration",
                        boolean().describe(
                            "False when the saved `connections[].authMode` is not the mode this \
                             process really sends under. A provider resolves its credential mode \
                             once at launch and is never rebuilt, so a save that flips the field \
                             cannot change the header this process sends — this is the fact that \
                             lets a panel say \"重启后生效\" about a credential instead of repeating \
                             the save's activation word. The sibling of \
                             `modelAgreesWithConfiguration`.",
                        ),
                    ),
                    (
                        "workspaceRoot",
                        string().describe(
                            "The path tool arguments resolve against, in the spelling this \
                             process canonicalised it to. A settings client writes \
                             `execution.execTierByWorkspace[workspaceRoot]` with **this** \
                             string: it is the only key the policy lookup can match.",
                        ),
                    ),
                    ("workspaceId", string()),
                    (
                        "approvalMode",
                        def_ref("approvalMode").describe(
                            "The saved preference. What this process really applies is \
                             `permissionMode`; the pair is what lets a panel say \"你的改动下次\
                             生效\" truthfully instead of showing a draft as if it were live.",
                        ),
                    ),
                    (
                        "permissionMode",
                        string_enum(&["interactive", "non_interactive", "auto", "yolo"]).describe(
                            "The mode the dispatch really uses this turn. Four values, matching \
                             `PermissionMode`'s own serde representation: writing \
                             `noninteractive` here (as this declaration did until 2026-11-18) \
                             named a value no frame can carry, and left `auto` undeclared — so a \
                             non-interactive or auto turn's own `runtime.describe` reply failed \
                             this contract. The fixture only ever exercised `interactive`, which \
                             is why it went unnoticed.",
                        ),
                    ),
                    ("interactive", boolean()),
                    ("uiAvailable", boolean()),
                    (
                        "interpreterGrant",
                        string()
                            .min_len(1)
                            .max_len(32)
                            .describe(
                                "The execution tier in force, or `unstated` when nobody stated \
                                 one (which is not \"read-only\"): a tier nobody chose keeps the \
                                 pre-tier behaviour exactly.",
                            ),
                    ),
                    (
                        "offeredTools",
                        array_of(string().min_len(1).max_len(128)).describe(
                            "Exactly the names the request's `tools` array resolves back to. No \
                             other list exists, so a tool the panel shows as offered is a tool \
                             the model really may call.",
                        ),
                    ),
                    (
                        "withheldTools",
                        array_of(
                            object([
                                ("name", string().min_len(1).max_len(128)),
                                (
                                    "reason",
                                    string().min_len(1).max_len(64).describe(
                                        "The layer-A rule code, not a paraphrase (`HG-U-EXEC`, \
                                         `HG-U-<8 hex>` for a tool denied by name).",
                                    ),
                                ),
                            ])
                            .required(["name", "reason"])
                            .closed(),
                        ),
                    ),
                    ("deniedTools", array_of(string().min_len(1).max_len(128))),
                    ("preApprovedTools", array_of(string().min_len(1).max_len(128))),
                    (
                        "capabilityFacts",
                        array_of(
                            object([
                                ("name", string().min_len(1).max_len(64)),
                                (
                                    "state",
                                    string_enum(&["supported", "unsupported", "unknown"]),
                                ),
                                (
                                    "source",
                                    string_enum(&["user", "probe", "metadata", "absent"]),
                                ),
                            ])
                            .required(["name", "state", "source"])
                            .closed(),
                        ),
                    ),
                    ("limits", object_bare()),
                    ("budgets", object_bare()),
                    ("hostServices", object_bare()),
                    (
                        "modelAgreesWithConfiguration",
                        boolean().describe(
                            "False when the model this process is running is not the one the \
                             configuration names. The one fact that lets a panel say \"这个改动\
                             下一回合生效\" without guessing.",
                        ),
                    ),
                ])
                .required([
                    "kind",
                    "schemaVersion",
                    "digest",
                    "configRevision",
                    "connectionsRevision",
                    "policyRevision",
                    "registryRevision",
                    "workspaceRoot",
                    "approvalMode",
                    "permissionMode",
                    "interactive",
                    "uiAvailable",
                    "interpreterGrant",
                    "offeredTools",
                    "withheldTools",
                    "deniedTools",
                    "preApprovedTools",
                    "capabilityFacts",
                    "limits",
                    "budgets",
                    "hostServices",
                    "modelAgreesWithConfiguration",
                ])
                .describe(
                    "The snapshot every consumer of \"what may this turn do\" reads: the \
                     prompt's capability section, the request's tool array and the panel's \
                     status all project this one object. Open on purpose (`additionalProperties` \
                     is not closed) because the snapshot is the growing half: new facts may \
                     arrive, but a required key may not disappear without a contract change.",
                ),
            ),
        ],
    )
}
