//! The cache epochs of one conversation, **rebuilt** from its events (CACHE Task 2).
//!
//! `contracts/context.md` §4 makes the `cache_epoch` table authoritative: one record per
//! `(profileId, epochId)`, opened by the first request that ran under that identity, closed by the
//! first request that ran under another one, with the loss the transition caused. This module
//! produces exactly those records — and it produces them **from the event log**, because that log
//! is this build's only truth. There is no second table to keep in step: a record is a projection
//! of `context_projection` events, so a store that lost its index can rebuild it and a reader can
//! check the index against the log.
//!
//! What a record can and cannot say about loss (design §8.2):
//!
//! * `lostPrefixTokens` is the **assembler's own estimate** of the prefix it was sending, and it
//!   carries the estimator's version — it is never a measurement of what the endpoint had cached.
//! * `actualLostTokens` is `None` whenever the provider did not report cache detail. It is never
//!   `0`: "nothing was lost" and "nobody said" are different facts, and a fabricated zero is the
//!   one number a reader cannot tell from a real one.
//! * a transition nobody explained (a legacy log, a request whose guard had no baseline) carries
//!   reason `unknown` rather than the nearest-looking reason.

use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::event::{BaselineSource, Category, EventEnvelope};

/// Where the estimator's version is stated, for a loss this build could only estimate.
///
/// The number in a `CacheLoss` is tokens: the prefix the assembler was sending when the epoch
/// changed. The version says which estimator produced it, so a later rebuild can tell a number
/// produced by this rule from one produced by an older one.
pub const LOSS_ESTIMATOR_VERSION: &str = "pet-context-prefix-tokens-v1";

/// One closed epoch's loss, as a record states it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CacheLoss {
    /// Why the epoch ended: `compaction`, `branch_fork`, `model_switch`, … or `unknown`.
    pub reason: String,
    /// The prefix the assembler was sending, in **estimated** tokens.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub lost_prefix_tokens: Option<u64>,
    /// Which estimator produced `lostPrefixTokens`.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub estimator_version: Option<String>,
    /// What the provider reported losing. `None` = it reported nothing; never `0`.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub actual_lost_tokens: Option<u64>,
    /// Constant `true`: an invalidation that is not recorded is a silent epoch change (rule E4).
    pub recorded: bool,
}

/// One `(profileId, epochId)` record, contract-shaped (`contracts/context.md` §4.2).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CacheEpochRecord {
    pub kind: String,
    pub epoch_version: String,
    pub epoch_id: String,
    pub profile_id: String,
    /// The epoch identity the projection stated (profile, session, branch, provider, model, role,
    /// stable revision, tool schema).
    pub identity: Value,
    /// The stable bytes the epoch was derived from, as digests.
    pub stable_bytes: Value,
    pub opened_at: String,
    pub closed_at: Option<String>,
    /// The transition out of this epoch, when one happened.
    pub invalidation: Option<EpochInvalidation>,
    /// The request that opened it, for a reader who wants to look at the prompt itself.
    pub opened_by_request: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EpochInvalidation {
    pub reason: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub cache_loss: Option<CacheLoss>,
}

/// One dispatched request's cache identity, as read back from the log.
#[derive(Clone, Debug, PartialEq)]
pub struct StoredProjection {
    pub sequence: u64,
    pub epoch_id: String,
    pub projection_id: String,
    pub identity: Value,
    pub stable_bytes: Value,
    /// The builder's `request_projection`, verbatim.
    pub projection: Value,
    /// The builder's `prefix_assertion`, when one was made.
    pub assertion: Option<Value>,
    pub baseline_source: BaselineSource,
    /// How many times the prefix had been replaced when this request was made.
    pub drift_generation: u64,
}

impl StoredProjection {
    /// The `profileId` this request was made as, from the identity it stated.
    pub fn profile_id(&self) -> &str {
        self.identity
            .get("profileId")
            .and_then(Value::as_str)
            .unwrap_or_default()
    }
}

/// Every projection this log holds, in sequence order.
pub fn projections(events: &[EventEnvelope]) -> Vec<StoredProjection> {
    let mut out = Vec::new();
    for event in events {
        if event.category != Category::ContextProjection {
            continue;
        }
        let Some(epoch_id) = event.payload.get("epochId").and_then(Value::as_str) else {
            continue;
        };
        let Some(projection) = event.payload.get("projection") else {
            continue;
        };
        let projection_id = projection
            .get("projectionId")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        let identity = projection
            .get("epochIdentity")
            .cloned()
            .unwrap_or(Value::Null);
        // The digests of the stable bytes are what an epoch was derived from; the projection
        // states them beside the identity, so a record can quote them without re-reading a prompt.
        let stable_bytes = serde_json::json!({
            "systemPromptDigest": projection.get("systemPromptDigest").cloned().unwrap_or(Value::Null),
            "summaryDigest": projection.get("summaryDigest").cloned().unwrap_or(Value::Null),
        });
        let baseline_source = event
            .payload
            .get("baselineSource")
            .and_then(Value::as_str)
            .map(|name| match name {
                "process" => BaselineSource::Process,
                "durable" => BaselineSource::Durable,
                _ => BaselineSource::None,
            })
            .unwrap_or(BaselineSource::None);
        out.push(StoredProjection {
            sequence: event.sequence,
            epoch_id: epoch_id.to_string(),
            projection_id,
            identity,
            stable_bytes,
            projection: projection.clone(),
            assertion: event.payload.get("assertion").cloned(),
            baseline_source,
            drift_generation: event
                .payload
                .get("driftGeneration")
                .and_then(Value::as_u64)
                .unwrap_or(0),
        });
    }
    out
}

/// The last projection this log holds, which is the baseline a **restart** compares against.
///
/// `None` is an answer too: a log written before this record existed has no projection, and the
/// caller must then say "no baseline" rather than "nothing changed".
pub fn latest_projection(events: &[EventEnvelope]) -> Option<StoredProjection> {
    projections(events).pop()
}

/// The `(profileId, epochId)` records of this log.
///
/// One record per epoch, in the order the epochs were opened. A record is closed by the first
/// request that ran under **another** epoch, and its invalidation is that request's own reason:
/// the assertion it made states why the domain changed and what the change cost, which is the
/// only place that fact exists.
pub fn rebuild(events: &[EventEnvelope]) -> Vec<CacheEpochRecord> {
    let mut records: Vec<CacheEpochRecord> = Vec::new();
    // The **open** record per profile. The contract's key is `(profileId, epochId)`, so a profile
    // is a domain of its own: two profiles cannot close or reuse each other's epoch even when
    // they share an epoch id (rule E6). One open record per profile, and every domain switch
    // closes it before the next one opens.
    let mut open: std::collections::BTreeMap<String, usize> = std::collections::BTreeMap::new();
    for projection in projections(events) {
        let profile = projection.profile_id().to_string();
        if let Some(&index) = open.get(&profile) {
            if records[index].epoch_id == projection.epoch_id {
                // Another request inside the epoch that is already open: idempotent, and the
                // only case that must not mint a record.
                continue;
            }
            // A different epoch for this profile: close the open record with **this** request's
            // reason, then fall through and open the new one. Doing it in this order is what
            // makes `at most one open record` true for any sequence — including A→B→A, where the
            // second A is a new opening rather than a revival of the closed one.
            let record = &mut records[index];
            record.closed_at = Some(projection.opened_at());
            record.invalidation = Some(invalidation(&projection));
        }
        records.push(opening(&projection));
        open.insert(profile, records.len() - 1);
    }
    records
}

impl StoredProjection {
    /// The contract's record key: a profile and an epoch id together.
    pub fn key(&self) -> (&str, &str) {
        (self.profile_id(), &self.epoch_id)
    }

    fn opened_at(&self) -> String {
        self.projection
            .get("recordedAt")
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| format!("sequence:{}", self.sequence))
    }
}

fn opening(projection: &StoredProjection) -> CacheEpochRecord {
    CacheEpochRecord {
        kind: "cache_epoch".to_string(),
        epoch_version: "g1-epoch-v1".to_string(),
        epoch_id: projection.epoch_id.clone(),
        profile_id: projection.profile_id().to_string(),
        identity: projection.identity.clone(),
        stable_bytes: projection.stable_bytes.clone(),
        opened_at: projection.opened_at(),
        closed_at: None,
        invalidation: None,
        opened_by_request: projection.projection_id.clone(),
    }
}

/// The transition out of the previous epoch, taken from the assertion **this** request made.
fn invalidation(projection: &StoredProjection) -> EpochInvalidation {
    let loss = projection
        .assertion
        .as_ref()
        .and_then(|assertion| assertion.get("cacheLoss"))
        .filter(|loss| !loss.is_null());
    let Some(loss) = loss else {
        // No assertion, or one that carried no loss: this build cannot say why the domain moved.
        // `unknown` is the honest answer and it is not the same as "nothing was lost".
        return EpochInvalidation {
            reason: "unknown".to_string(),
            cache_loss: Some(CacheLoss {
                reason: "unknown".to_string(),
                lost_prefix_tokens: None,
                estimator_version: None,
                actual_lost_tokens: None,
                recorded: true,
            }),
        };
    };
    let reason = loss
        .get("reason")
        .and_then(Value::as_str)
        .unwrap_or("unknown")
        .to_string();
    let estimated = loss.get("lostPrefixTokens").and_then(Value::as_u64);
    EpochInvalidation {
        reason: reason.clone(),
        cache_loss: Some(CacheLoss {
            reason,
            lost_prefix_tokens: estimated,
            estimator_version: estimated.map(|_| LOSS_ESTIMATOR_VERSION.to_string()),
            // The assertion is this build's own reasoning about its prefix. Whether the endpoint
            // had anything cached, and what it lost, is the provider's report and nobody else's:
            // absent that report this stays `None`, never a zero.
            actual_lost_tokens: None,
            recorded: true,
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::event::{FsyncScope, Watermark};
    use pet_kernel::Identity;
    use serde_json::json;

    fn identity() -> Identity {
        Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        )
    }

    fn projection_event(
        sequence: u64,
        epoch: &str,
        profile: &str,
        drift: u64,
        baseline: &str,
        assertion: Option<Value>,
    ) -> EventEnvelope {
        EventEnvelope {
            event_id: format!("event:e{sequence}"),
            schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
            category: Category::ContextProjection,
            identity: identity(),
            sequence,
            watermark: Watermark::durable(
                "2026-11-23T00:00:00.000Z",
                "tx",
                FsyncScope::ProcessKill,
            ),
            recorded_at: format!("2026-11-23T00:00:{:02}.000Z", sequence),
            payload: json!({
                "epochId": epoch,
                "projection": {
                    "projectionId": format!("projection:p{sequence}"),
                    "epochId": epoch,
                    "epochIdentity": {
                        "contextRevision": 1 + sequence,
                        "profileId": profile,
                        "provider": "provider:openai_chat",
                        "model": "model:m",
                        "roleId": "",
                        "sessionId": "session:s",
                        "branchId": "branch:br",
                        "toolSchema": {"toolSchemaId": "tools:x", "digest": "sha256:aa", "toolNames": []}
                    },
                    "systemPromptDigest": "sha256:bb",
                    "summaryDigest": Value::Null,
                    "prefixRecords": [],
                    "prefixDigest": "sha256:cc",
                    "recordedAt": format!("2026-11-23T00:00:{:02}.000Z", sequence),
                },
                "assertion": assertion,
                "baselineSource": baseline,
                "driftGeneration": drift,
            }),
        }
    }

    fn transition(reason: &str, estimated: u64) -> Value {
        json!({
            "kind": "prefix_assertion",
            "assertionId": "assertion:x",
            "previousProjectionId": "projection:p1",
            "currentProjectionId": "projection:p2",
            "previousEpochId": "epoch:a",
            "currentEpochId": "epoch:b",
            "epochRelation": "cross_epoch",
            "verdict": "legal_invalidation",
            "comparison": {"method": "structured_message_prefix", "bytesStartWithCheckUsed": false,
                           "referenceComplete": true, "stableFieldsEqual": false,
                           "toolSchemaOrderEqual": true, "messagePrefix": null},
            "violations": [],
            "cacheLoss": {"reason": reason, "lostPrefixTokens": estimated, "recorded": true},
        })
    }

    /// One epoch per identity, opened by its first request and closed by the first request under
    /// another one — with that request's own reason and **estimated** loss. What the provider
    /// reported losing is `None`: this build has no such report, and a zero would be a
    /// fabricated measurement.
    #[test]
    fn an_epoch_is_opened_by_its_first_request_and_closed_by_the_next_domain() {
        let events = vec![
            projection_event(1, "epoch:a", "profile:p", 0, "none", None),
            projection_event(2, "epoch:a", "profile:p", 0, "process", None),
            projection_event(
                3,
                "epoch:b",
                "profile:p",
                0,
                "process",
                Some(transition("compaction", 1_120)),
            ),
            projection_event(4, "epoch:b", "profile:p", 0, "process", None),
        ];
        let records = rebuild(&events);
        assert_eq!(records.len(), 2, "one record per epoch: {records:#?}");
        assert_eq!(records[0].epoch_id, "epoch:a");
        assert_eq!(
            records[0].profile_id, "profile:p",
            "the record is scoped by profile"
        );
        assert_eq!(records[0].opened_by_request, "projection:p1");
        assert_eq!(
            records[0].opened_at, "2026-11-23T00:00:01.000Z",
            "the record opens at its first request"
        );
        assert_eq!(
            records[0].closed_at.as_deref(),
            Some("2026-11-23T00:00:03.000Z"),
            "and closes at the first request of the next domain"
        );
        let invalidation = records[0].invalidation.as_ref().expect("a transition");
        assert_eq!(invalidation.reason, "compaction");
        let loss = invalidation.cache_loss.as_ref().expect("a recorded loss");
        assert_eq!(loss.reason, "compaction");
        assert_eq!(
            loss.lost_prefix_tokens,
            Some(1_120),
            "the prefix it was sending"
        );
        assert_eq!(
            loss.estimator_version.as_deref(),
            Some(LOSS_ESTIMATOR_VERSION),
            "an estimate has to say which estimator produced it"
        );
        assert_eq!(
            loss.actual_lost_tokens, None,
            "the provider reported nothing, so the actual loss is unknown — never 0"
        );
        assert!(
            loss.recorded,
            "rule E4: an unrecorded invalidation is a silent change"
        );
        assert!(
            records[1].closed_at.is_none(),
            "the open epoch has no end yet: {:#?}",
            records[1]
        );
    }

    /// A transition nobody explained (no baseline, so no assertion) is `unknown` with no numbers
    /// — not the nearest-looking reason and not a zero loss.
    #[test]
    fn a_transition_without_an_assertion_is_unknown_rather_than_a_guess() {
        let events = vec![
            projection_event(1, "epoch:a", "profile:p", 0, "none", None),
            projection_event(2, "epoch:b", "profile:p", 1, "durable", None),
        ];
        let records = rebuild(&events);
        let invalidation = records[0].invalidation.as_ref().expect("a transition");
        assert_eq!(invalidation.reason, "unknown");
        let loss = invalidation.cache_loss.as_ref().expect("still recorded");
        assert_eq!(loss.lost_prefix_tokens, None);
        assert_eq!(loss.estimator_version, None);
        assert_eq!(loss.actual_lost_tokens, None);
        assert!(loss.recorded);
    }

    /// A→B→A: the second A is a **new** opening, and B must be closed by it. Any sequence leaves
    /// at most one open record, because every domain switch closes the open one first.
    #[test]
    fn a_sequence_that_comes_back_to_a_closed_epoch_opens_it_again() {
        let events = vec![
            projection_event(1, "epoch:a", "profile:p", 0, "none", None),
            projection_event(
                2,
                "epoch:b",
                "profile:p",
                0,
                "process",
                Some(transition("compaction", 10)),
            ),
            projection_event(
                3,
                "epoch:a",
                "profile:p",
                0,
                "process",
                Some(transition("branch_fork", 20)),
            ),
        ];
        let records = rebuild(&events);
        assert_eq!(records.len(), 3, "A, B and a new A: {records:#?}");
        let open: Vec<&str> = records
            .iter()
            .filter(|record| record.closed_at.is_none())
            .map(|record| record.epoch_id.as_str())
            .collect();
        assert_eq!(
            open,
            ["epoch:a"],
            "exactly one record is open, and it is the last domain"
        );
        assert_eq!(
            records[1].invalidation.as_ref().map(|i| i.reason.as_str()),
            Some("branch_fork"),
            "B was closed by the request that came back to A"
        );
        assert_eq!(
            records[0].invalidation.as_ref().map(|i| i.reason.as_str()),
            Some("compaction")
        );
    }

    /// A→B→C→B: the fourth request goes back to B's identity and is a fresh record; C is closed.
    #[test]
    fn any_sequence_keeps_one_open_record() {
        let events = vec![
            projection_event(1, "epoch:a", "profile:p", 0, "none", None),
            projection_event(
                2,
                "epoch:b",
                "profile:p",
                0,
                "process",
                Some(transition("compaction", 1)),
            ),
            projection_event(
                3,
                "epoch:c",
                "profile:p",
                0,
                "process",
                Some(transition("model_switch", 2)),
            ),
            projection_event(
                4,
                "epoch:b",
                "profile:p",
                0,
                "process",
                Some(transition("role_switch", 3)),
            ),
            projection_event(5, "epoch:b", "profile:p", 0, "process", None),
        ];
        let records = rebuild(&events);
        assert_eq!(
            records.iter().filter(|r| r.closed_at.is_none()).count(),
            1,
            "at most one open record, for any sequence: {records:#?}"
        );
        assert_eq!(records.len(), 4, "A, B, C and the re-opened B");
        assert_eq!(records.last().expect("a record").epoch_id, "epoch:b");
        assert_eq!(
            records[2].invalidation.as_ref().map(|i| i.reason.as_str()),
            Some("role_switch"),
            "C is closed by the request that returned to B"
        );
    }

    /// Repeating the same projection is idempotent: one record per epoch, however many requests it
    /// carries.
    #[test]
    fn repeated_projections_of_one_epoch_are_one_record() {
        let events = vec![
            projection_event(1, "epoch:a", "profile:p", 0, "none", None),
            projection_event(2, "epoch:a", "profile:p", 0, "process", None),
            projection_event(3, "epoch:a", "profile:p", 0, "process", None),
        ];
        let records = rebuild(&events);
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].opened_by_request, "projection:p1");
        assert!(records[0].closed_at.is_none());
    }

    /// The record's key is `(profileId, epochId)`: two profiles that share an epoch id are two
    /// domains, and neither may close or reuse the other's record (rule E6).
    #[test]
    fn two_profiles_sharing_an_epoch_id_never_close_each_other() {
        let events = vec![
            projection_event(1, "epoch:x", "profile:a", 0, "none", None),
            projection_event(2, "epoch:x", "profile:b", 0, "none", None),
            projection_event(3, "epoch:x", "profile:a", 0, "process", None),
        ];
        let records = rebuild(&events);
        assert_eq!(records.len(), 2, "one per profile: {records:#?}");
        let a = records
            .iter()
            .find(|r| r.profile_id == "profile:a")
            .expect("a");
        let b = records
            .iter()
            .find(|r| r.profile_id == "profile:b")
            .expect("b");
        assert_eq!(a.epoch_id, "epoch:x");
        assert_eq!(b.epoch_id, "epoch:x");
        assert!(a.closed_at.is_none(), "profile:a's epoch is still open");
        assert!(b.closed_at.is_none(), "profile:b's epoch is still open");
        assert!(
            a.invalidation.is_none() && b.invalidation.is_none(),
            "neither closed the other"
        );
    }

    /// A log written before this record existed holds no projection: no epochs, and no baseline.
    /// The absence is stated, not papered over.
    #[test]
    fn a_legacy_log_has_no_epochs_and_no_baseline() {
        let events = vec![EventEnvelope {
            event_id: "event:e1".to_string(),
            schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
            category: Category::UserIntent,
            identity: identity(),
            sequence: 1,
            watermark: Watermark::durable(
                "2026-11-23T00:00:00.000Z",
                "tx",
                FsyncScope::ProcessKill,
            ),
            recorded_at: "2026-11-23T00:00:00.000Z".to_string(),
            payload: json!({"text": "hello"}),
        }];
        assert!(rebuild(&events).is_empty());
        assert!(
            latest_projection(&events).is_none(),
            "no baseline to compare against"
        );
    }
}
