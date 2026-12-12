//! Identity scopes from the G1-1 contract (`contracts/identity.schema.json`).
//!
//! Every id is `namespace:opaque-id`; a short id carries meaning only inside its
//! parent scope, so the scope fields travel with it instead of being looked up.

use serde::{Deserialize, Serialize};

/// `^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$`
pub fn is_namespaced_id(value: &str) -> bool {
    if value.len() < 3 || value.len() > 256 {
        return false;
    }
    let Some((namespace, opaque)) = value.split_once(':') else {
        return false;
    };
    if namespace.is_empty() || namespace.len() < 2 || namespace.len() > 32 {
        return false;
    }
    let mut namespace_chars = namespace.bytes();
    let Some(first) = namespace_chars.next() else {
        return false;
    };
    if !first.is_ascii_lowercase() {
        return false;
    }
    if !namespace_chars
        .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
    {
        return false;
    }
    if opaque.is_empty() || opaque.len() > 220 {
        return false;
    }
    let mut opaque_chars = opaque.bytes();
    let Some(head) = opaque_chars.next() else {
        return false;
    };
    if !head.is_ascii_alphanumeric() {
        return false;
    }
    opaque_chars
        .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'~' | b'-'))
}

/// The G1-1 scope carried by every event, receipt and RPC request.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Identity {
    pub profile_id: String,
    pub instance_id: String,
    pub instance_epoch: u64,
    pub backend_id: String,
    pub session_id: String,
    pub branch_id: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub turn_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub request_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub operation_id: Option<String>,
}

impl Identity {
    pub fn new(
        profile_id: &str,
        instance_id: &str,
        instance_epoch: u64,
        backend_id: &str,
        session_id: &str,
        branch_id: &str,
    ) -> Identity {
        Identity {
            profile_id: profile_id.to_string(),
            instance_id: instance_id.to_string(),
            instance_epoch,
            backend_id: backend_id.to_string(),
            session_id: session_id.to_string(),
            branch_id: branch_id.to_string(),
            turn_id: None,
            request_id: None,
            operation_id: None,
        }
    }

    pub fn with_turn(&self, turn_id: &str) -> Identity {
        let mut next = self.clone();
        next.turn_id = Some(turn_id.to_string());
        next
    }

    pub fn with_request(&self, request_id: &str) -> Identity {
        let mut next = self.clone();
        next.request_id = Some(request_id.to_string());
        next
    }

    pub fn with_operation(&self, operation_id: &str) -> Identity {
        let mut next = self.clone();
        next.operation_id = Some(operation_id.to_string());
        next
    }

    /// `(profileId, backendId, sessionId, branchId)` — the scope a submission is
    /// deduplicated in, minus the submission id itself.
    pub fn scope_key(&self) -> (String, String, String, String) {
        (
            self.profile_id.clone(),
            self.backend_id.clone(),
            self.session_id.clone(),
            self.branch_id.clone(),
        )
    }

    pub fn validate(&self) -> Result<(), String> {
        for (field, value) in [
            ("profileId", &self.profile_id),
            ("instanceId", &self.instance_id),
            ("backendId", &self.backend_id),
            ("sessionId", &self.session_id),
            ("branchId", &self.branch_id),
        ] {
            if !is_namespaced_id(value) {
                return Err(format!(
                    "identity.{field} is not a namespaced id: {value:?}"
                ));
            }
        }
        for (field, value) in [
            ("turnId", &self.turn_id),
            ("requestId", &self.request_id),
            ("operationId", &self.operation_id),
        ] {
            if let Some(value) = value {
                if !is_namespaced_id(value) {
                    return Err(format!(
                        "identity.{field} is not a namespaced id: {value:?}"
                    ));
                }
            }
        }
        if self.instance_epoch == 0 {
            return Err("identity.instanceEpoch must be >= 1".to_string());
        }
        Ok(())
    }

    pub fn to_value(&self) -> serde_json::Value {
        serde_json::to_value(self).expect("identity serializes")
    }
}

/// The dedup key of a submission: `(profile, backend, session, branch, submission)`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DedupKey {
    pub profile_id: String,
    pub backend_id: String,
    pub session_id: String,
    pub branch_id: String,
    pub submission_id: String,
}

impl DedupKey {
    pub fn from_identity(identity: &Identity, submission_id: &str) -> DedupKey {
        DedupKey {
            profile_id: identity.profile_id.clone(),
            backend_id: identity.backend_id.clone(),
            session_id: identity.session_id.clone(),
            branch_id: identity.branch_id.clone(),
            submission_id: submission_id.to_string(),
        }
    }

    /// Stable text form for the storage primary key. Field order is fixed; the
    /// separator cannot appear in a namespaced id, so the mapping is injective.
    pub fn storage_key(&self) -> String {
        format!(
            "{}\u{1f}{}\u{1f}{}\u{1f}{}\u{1f}{}",
            self.profile_id, self.backend_id, self.session_id, self.branch_id, self.submission_id
        )
    }

    pub fn validate(&self) -> Result<(), String> {
        for (field, value) in [
            ("profileId", &self.profile_id),
            ("backendId", &self.backend_id),
            ("sessionId", &self.session_id),
            ("branchId", &self.branch_id),
            ("submissionId", &self.submission_id),
        ] {
            if !is_namespaced_id(value) {
                return Err(format!(
                    "dedupKey.{field} is not a namespaced id: {value:?}"
                ));
            }
        }
        Ok(())
    }

    pub fn to_value(&self) -> serde_json::Value {
        serde_json::to_value(self).expect("dedup key serializes")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_contract_shaped_ids() {
        for id in [
            "profile:default",
            "instance:7f3a-01",
            "session:s-1",
            "branch:b.main",
            "submission:sub_0001",
            "a-b:Z9",
        ] {
            assert!(is_namespaced_id(id), "{id} must be accepted");
        }
    }

    #[test]
    fn rejects_malformed_ids() {
        for id in [
            "",
            "noseparator",
            "1bad:x",
            "UPPER:x",
            ":opaque",
            "ns:",
            "ns:-leading",
            "ns:has space",
            "ns:has/slash",
        ] {
            assert!(!is_namespaced_id(id), "{id:?} must be rejected");
        }
    }

    #[test]
    fn storage_key_is_injective_over_the_contract_fields() {
        let key = DedupKey {
            profile_id: "profile:p".into(),
            backend_id: "backend:b".into(),
            session_id: "session:s".into(),
            branch_id: "branch:br".into(),
            submission_id: "submission:x".into(),
        };
        let moved = DedupKey {
            submission_id: "submission:y".into(),
            ..key.clone()
        };
        assert_ne!(key.storage_key(), moved.storage_key());
    }

    #[test]
    fn identity_serializes_only_present_scope_fields() {
        let identity = Identity::new(
            "profile:p",
            "instance:i",
            3,
            "backend:b",
            "session:s",
            "branch:br",
        );
        let value = identity.to_value();
        assert_eq!(value["instanceEpoch"], 3);
        assert!(value.get("turnId").is_none());
        identity.validate().expect("valid identity");
    }
}
