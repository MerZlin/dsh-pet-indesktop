//! `identity.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/identity.schema.json (frozen by G1-10).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/identity.schema.json",
        "G1-1 Identity and Submission Acceptance",
        object([
            (
                "identity",
                object([
                    ("profileId", def_ref("profileId")),
                    ("instanceId", def_ref("instanceId")),
                    ("instanceEpoch", def_ref("instanceEpoch")),
                    ("backendId", def_ref("backendId")),
                    ("sessionId", def_ref("sessionId")),
                    ("branchId", def_ref("branchId")),
                    ("turnId", def_ref("turnId")),
                    ("requestId", def_ref("requestId")),
                    ("operationId", def_ref("operationId")),
                    ("petId", integer().min(0).max(128)),
                    ("origin", string().min_len(1).max_len(256)),
                ])
                .required([
                    "profileId",
                    "instanceId",
                    "instanceEpoch",
                    "backendId",
                    "sessionId",
                    "branchId",
                ])
                .closed(),
            ),
            (
                "submission",
                object([
                    ("submissionId", def_ref("submissionId")),
                    ("payload", object_bare()),
                    ("payloadDigest", string().pattern("^sha256:[0-9a-f]{64}$")),
                ])
                .required(["submissionId", "payload"])
                .closed(),
            ),
            ("acceptanceReceipt", def_ref("acceptanceReceipt")),
        ])
        .required(["identity", "submission"])
        .closed(),
        vec![
            (
                "namespacedId",
                string()
                    .min_len(3)
                    .max_len(256)
                    .pattern("^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$"),
            ),
            ("profileId", def_ref("namespacedId")),
            ("instanceId", def_ref("namespacedId")),
            ("backendId", def_ref("namespacedId")),
            ("sessionId", def_ref("namespacedId")),
            ("branchId", def_ref("namespacedId")),
            ("turnId", def_ref("namespacedId")),
            ("requestId", def_ref("namespacedId")),
            ("operationId", def_ref("namespacedId")),
            ("submissionId", def_ref("namespacedId")),
            ("instanceEpoch", integer().min(1)),
            (
                "acceptanceReceipt",
                object([
                    ("receiptId", def_ref("namespacedId")),
                    ("acceptedSequence", integer().min(1)),
                    ("acceptedAt", string().format("date-time")),
                    ("payloadDigest", string().pattern("^sha256:[0-9a-f]{64}$")),
                    ("status", const_str("accepted")),
                    ("resultRef", string().min_len(1).max_len(512)),
                ])
                .required([
                    "receiptId",
                    "acceptedSequence",
                    "acceptedAt",
                    "payloadDigest",
                    "status",
                ])
                .closed(),
            ),
        ],
    )
}
