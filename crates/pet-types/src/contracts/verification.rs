//! `verification.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/verification.schema.json (frozen by G1-10).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/verification.schema.json",
        "G1-2 VerificationResult",
        object([
                    ("verificationId", def_ref("namespacedId")),
                    ("schemaVersion", const_str("g1-verification-v1")),
                    ("target", def_ref("verificationTarget")),
                    ("claim", def_ref("claim")),
                    ("verifier", def_ref("verifier")),
                    ("evidence", array_of(
                        def_ref("evidenceItem"),
                    )
                    .min_items(1)
                    .describe("At least one item. Independence and kind decide whether the verdict may be verified.")),
                    ("environment", def_ref("environment")),
                    ("verdict", def_ref("verdict")),
                    ("reasonCodes", array_of(
                        def_ref("reasonCode"),
                    )),
                    ("manualRequired", def_ref("manualRequired")),
                    ("selfReportUsedAsEvidence", const_bool(false)
                    .describe("A model self-report never counts as evidence. Setting this true is a contract violation, not a configuration.")),
                    ("verifiedAt", def_ref("timestamp")),
                    ("supersedes", one_of(vec![
                        def_ref("namespacedId"),
                        null_type(),
                    ])),
                    ("notes", string()
                    .max_len(4096)),
                ])
                .required(["verificationId", "schemaVersion", "target", "claim", "verifier", "evidence", "environment", "verdict", "selfReportUsedAsEvidence", "verifiedAt"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("verdict", const_str("manual_required")),
                        ])
                        .required(["verdict"]),
                        requires(["manualRequired"]),
                    ),
                    when(
                        requires(["manualRequired"]),
                        properties_only([
                            ("verdict", const_str("manual_required")),
                        ]),
                    ),
                ])
                .describe("Closes a task claim with independent file/test/environment evidence. A model self-report is never a verification result, and a claim that cannot be machine-verified is manual_required, never verified.")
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
            ("verdict", enum_strs(&["verified", "failed", "inconclusive", "manual_required"])
            .typed(TypeName::String)
            .describe("verified = an independent judgement passed the claim; failed = it judged and the work did not meet the criterion; inconclusive = the verifier ran and could not judge (no criterion, no runnable command, environment not reproducible, its own deadline or capture bound) — the turn terminal separates those two (`verification_failed` vs `verification_inconclusive`, D4.5-A8); manual_required = a human must judge, bound to the `manualRequired` block by rules V3/V4 — **admitted and annotated, produced by nothing in 4.5**: there is no human-verification entry, and a human rubric may not approve completion, so do not wire a producer for it.")),
            ("independence", enum_strs(&["self", "same_process", "separate_process", "separate_host", "human"])
            .typed(TypeName::String)
            .describe("self and same_process are not independent verification. Only separate_process, separate_host and human may carry a verified verdict.")),
            ("verificationTarget", object([
                ("profileId", def_ref("namespacedId")),
                ("backendId", def_ref("namespacedId")),
                ("sessionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")),
                ("turnId", def_ref("namespacedId")),
                ("operationId", def_ref("namespacedId")),
                ("deliveryId", def_ref("namespacedId")),
            ])
            .required(["profileId", "backendId", "sessionId", "branchId", "turnId"])
            .closed()),
            ("claim", object([
                ("claimId", def_ref("namespacedId")),
                ("claimKind", enum_strs(&["task_completion", "fix_verified", "migration_verified", "parity_verified", "performance_budget", "artifact_built"])
                .typed(TypeName::String)),
                ("claimedBy", enum_strs(&["model", "user", "system", "scheduler"])
                .typed(TypeName::String)
                .describe("claimKind claimedBy=model is a proposal. It never becomes verified without independent evidence.")),
                ("claimedAt", def_ref("timestamp")),
                ("claimSummary", string()
                .max_len(2048)),
            ])
            .required(["claimId", "claimKind", "claimedBy", "claimedAt"])
            .closed()),
            ("verifier", object([
                ("kind", enum_strs(&["automated_test", "file_probe", "process_probe", "environment_probe", "human_attestation", "composite"])
                .typed(TypeName::String)),
                ("verifierId", string()
                .min_len(1)
                .max_len(256)),
                ("independence", def_ref("independence")),
                ("implementationVersion", string()
                .min_len(1)
                .max_len(128)),
                ("ranAt", def_ref("timestamp")),
                ("actorRef", string()
                .max_len(256)
                .describe("Who or what is being verified (for example the model turn id). Recorded so a verifier that is also the actor can be detected.")),
            ])
            .required(["kind", "verifierId", "independence", "implementationVersion"])
            .closed()),
            ("evidenceItem", object([
                ("evidenceId", def_ref("namespacedId")),
                ("kind", enum_strs(&["command_output", "exit_code", "test_report", "file_state", "file_digest", "process_state", "environment_snapshot", "human_attestation"])
                .typed(TypeName::String)
                .describe("There is deliberately no self_report kind. Model prose is not evidence of any kind.")),
                ("independence", def_ref("independence")),
                ("capturedAt", def_ref("timestamp")),
                ("reference", def_ref("evidenceReference")),
                ("digest", def_ref("digest")),
                ("artifactRef", string()
                .min_len(1)
                .max_len(512)),
                ("confirms", enum_strs(&["present", "absent", "pass", "fail", "match", "mismatch"])
                .typed(TypeName::String)),
                ("summary", string()
                .max_len(4096)),
                ("exitCode", one_of(vec![
                    integer(),
                    null_type(),
                ])
                .describe("Process exit status when the evidence came from a command. Required (and explicit, null if the process never exited) whenever kind is command_output or exit_code.")),
            ])
            .required(["evidenceId", "kind", "independence", "capturedAt", "reference", "digest"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("kind", enum_strs(&["command_output", "exit_code"])),
                    ])
                    .required(["kind"]),
                    requires(["exitCode"]),
                ),
            ])),
            ("evidenceReference", object([
                ("refType", enum_strs(&["command", "path", "uri", "attestation"])
                .typed(TypeName::String)),
                ("command", object([
                    ("argv", array_of(
                        string()
                        .max_len(4096),
                    )
                    .min_items(1)),
                    ("cwd", string()
                    .max_len(4096)),
                    ("shell", enum_strs(&["argv", "bash", "powershell", "cmd"])
                    .typed(TypeName::String)),
                ])
                .required(["argv"])
                .closed()),
                ("path", string()
                .max_len(4096)),
                ("uri", string()
                .max_len(4096)),
                ("attestation", string()
                .max_len(4096)),
            ])
            .required(["refType"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("refType", const_str("command")),
                    ])
                    .required(["refType"]),
                    requires(["command"]),
                ),
                when(
                    properties_only([
                        ("refType", const_str("path")),
                    ])
                    .required(["refType"]),
                    requires(["path"]),
                ),
                when(
                    properties_only([
                        ("refType", const_str("uri")),
                    ])
                    .required(["refType"]),
                    requires(["uri"]),
                ),
                when(
                    properties_only([
                        ("refType", const_str("attestation")),
                    ])
                    .required(["refType"]),
                    requires(["attestation"]),
                ),
            ])),
            ("environment", object([
                ("environmentRef", string()
                .min_len(1)
                .max_len(256)),
                ("os", string()
                .min_len(1)
                .max_len(64)),
                ("osVersion", string()
                .max_len(128)),
                ("arch", string()
                .min_len(1)
                .max_len(64)),
                ("runtimeVersion", string()
                .min_len(1)
                .max_len(128)),
                ("workingDir", string()
                .min_len(1)
                .max_len(4096)),
                ("recipeRef", string()
                .max_len(512)
                .describe("Reference to the environment recipe used to reproduce the run. A verification without a reproducible environment card is weak evidence and must say so.")),
                ("capturedAt", def_ref("timestamp")),
            ])
            .required(["environmentRef", "os", "arch", "runtimeVersion", "workingDir"])
            .closed()),
            ("manualRequired", object([
                ("reason", enum_strs(&["no_machine_check_available", "requires_physical_device", "requires_human_judgment", "requires_external_account", "environment_not_reproducible", "evidence_unreadable"])
                .typed(TypeName::String)),
                ("requiredRole", string()
                .min_len(1)
                .max_len(128)),
                ("instructions", string()
                .min_len(1)
                .max_len(4096)),
                ("blockingEvidence", array_of(
                    def_ref("namespacedId"),
                )),
                ("acceptedArtifacts", array_of(
                    string()
                    .max_len(128),
                )
                .describe("What the human must attach for the claim to be closed (for example screenshot, signed checklist, serial log).")),
                ("expiresAt", def_ref("timestamp")),
            ])
            .required(["reason", "requiredRole", "instructions"])
            .closed()),
            ("reasonCode", object([
                ("code", string()
                .min_len(3)
                .max_len(96)
                .pattern("^[a-z][a-z0-9_]{2,95}$")),
                ("detail", string()
                .max_len(1024)),
            ])
            .required(["code"])
            .closed()),
        ],
    )
}
