//! Per-request usage accounting: what one request measured, what a turn adds up to,
//! and what a missing provider report must not be allowed to hide.
//!
//! Three rules from `contracts/context.md` shape this module:
//!
//! - **L6** — a request without a provider report is recorded explicitly
//!   (`provider_missing`, zero token fields, a reason), never as a zero observation.
//! - **L8** — `inputTokens` is the provider's *full* input; `cachedInputTokens` is a
//!   subset of it. A cache hit changes the bill, not the input.
//! - **T3** — an estimate is not a usage record. Where the budget has to charge
//!   something for an unreported request, the charge is a [`UsageEstimate`] with its
//!   estimator version, kept out of every measured figure.
//!
//! **W8-BUDGET ①: an absence is not one thing.** `provider_missing` covers two
//! different situations, and until this batch they were charged as if they were the
//! same one:
//!
//! * the endpoint **served** the request and sent no usage object — a real gap in what
//!   this build knows, so the charge is an estimate of a request that really ran;
//! * the endpoint sent **no body at all** (an error status, a refused connection, a
//!   cancellation before the first byte) — nothing was served, so there is nothing to
//!   estimate. The charge is a *reservation* against the budget, and the request is
//!   named in its own list instead of in the estimated total.
//!
//! [`RequestAnswer`] is that distinction, decided from the absence reason rather than
//! stored as a second flag: the reason is already durable per row, so a restart can
//! re-derive which charge it was looking at without trusting a stored boolean.
//!
//! The cache half of the record consumes the context builder's `cache_epoch`, which
//! is a digest of the stable prefix: the same epoch between two requests means the
//! prefix bytes are the same, so their cached-input numbers are comparable. A changed
//! epoch is a legal invalidation, not a cache miss to be scored.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::suffix;
use pet_context::ContextComposition;
use pet_kernel::ports::{Usage, UsageSource, USAGE_MISSING_PROVIDER_DID_NOT_REPORT};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::{BlobRef, Identity, ProviderOutcome};

/// The estimator this build charges with when a provider reported nothing. Versioned
/// so a stored estimate can be re-derived rather than trusted.
pub const USAGE_ESTIMATOR_VERSION: &str = "pet-loop-bytes4-v1";

/// Which logical request a row belongs to (`contracts/context.md` §8.1). The contract
/// uses these names to explain a turn's composition — the real incident it was written
/// from was ten `planner` requests and one `answer`.
///
/// `Compaction` is the row for the request that writes a cut's summary: that summary is
/// model-written and validated, so it is a request on the wire like any other and it is
/// booked like one.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RequestKind {
    Planner,
    Answer,
    Compaction,
    Finalization,
}

impl RequestKind {
    pub fn as_str(self) -> &'static str {
        match self {
            RequestKind::Planner => "planner",
            RequestKind::Answer => "answer",
            RequestKind::Compaction => "compaction",
            RequestKind::Finalization => "finalization",
        }
    }
}

/// A conservative charge for a request whose usage the provider never reported.
///
/// It exists so a token budget cannot be bypassed by a silent provider; it is never
/// part of a measured total and never travels in the `usage` channel.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UsageEstimate {
    pub estimator_version: String,
    pub input_tokens: u64,
    pub output_tokens: u64,
}

impl UsageEstimate {
    pub fn total(&self) -> u64 {
        self.input_tokens + self.output_tokens
    }
}

/// Whether the endpoint behind a request ever answered it (W8-BUDGET ①).
///
/// Two `provider_missing` rows can mean opposite things, and the difference is the
/// reason the row carries, not a separate flag:
///
/// * [`RequestAnswer::Served`] — an answer came back and its usage object did not
///   (`provider_did_not_report`). The request really ran, so a charge for it is an
///   **estimate** of a served request, and the turn's usage is genuinely incomplete.
/// * [`RequestAnswer::NoAnswer`] — the endpoint produced no body at all
///   (`http_error_no_body`, `cancelled_before_first_usage`). Nothing was served, so
///   there is nothing to estimate: the charge is a **reservation** against the budget,
///   kept out of the estimated total and named in its own list.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RequestAnswer {
    Served,
    NoAnswer,
}

impl RequestAnswer {
    /// What the absence behind this usage says about whether the request was served.
    ///
    /// A measured usage is served by definition. An absence whose reason is anything
    /// other than `provider_did_not_report` states that no provider body arrived.
    pub fn of(usage: &Usage) -> RequestAnswer {
        if usage.is_measured() {
            return RequestAnswer::Served;
        }
        match usage
            .missing
            .as_ref()
            .map(|missing| missing.reason.as_str())
        {
            Some(USAGE_MISSING_PROVIDER_DID_NOT_REPORT) => RequestAnswer::Served,
            // Every other absence is one the endpoint said nothing on. A reason this
            // build does not know is treated the same way: charging it as an estimate
            // of a served request is the claim that needs evidence, not the reverse.
            _ => RequestAnswer::NoAnswer,
        }
    }

    pub fn is_served(self) -> bool {
        matches!(self, RequestAnswer::Served)
    }
}

/// What this turn can say about the provider's prompt cache for one request.
///
/// `hit_rate` is `None` unless the provider reported cached input: an unreported
/// cache is unknown, and reporting it as 0 % would be a fabricated observation. The
/// delta is only stated when the prefix did not change, because a changed epoch
/// invalidates the comparison the delta would imply.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CacheObservation {
    pub previous_epoch_id: Option<String>,
    pub prefix_epoch_unchanged: bool,
    pub cached_input_tokens: Option<u64>,
    pub previous_cached_input_tokens: Option<u64>,
    pub cached_delta: Option<i64>,
    pub hit_rate: Option<f64>,
}

impl CacheObservation {
    pub fn observe(
        previous: Option<&RequestUsageRecord>,
        epoch_id: &str,
        usage: &Usage,
    ) -> CacheObservation {
        let previous_epoch_id = previous.map(|row| row.epoch_id.clone());
        let unchanged = previous_epoch_id.as_deref() == Some(epoch_id);
        let previous_cached = previous.and_then(|row| row.usage.cached_input_tokens);
        let cached_delta = match (unchanged, usage.cached_input_tokens, previous_cached) {
            (true, Some(current), Some(previous)) => Some(current as i64 - previous as i64),
            _ => None,
        };
        CacheObservation {
            previous_epoch_id,
            prefix_epoch_unchanged: unchanged,
            cached_input_tokens: usage.cached_input_tokens,
            previous_cached_input_tokens: previous_cached,
            cached_delta,
            hit_rate: usage.hit_rate(),
        }
    }
}

/// One request's usage row — the authoritative per-request fact of a turn.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RequestUsageRecord {
    pub request_id: String,
    pub request_kind: RequestKind,
    /// Retry ordinal of this attempt within its logical request.
    pub attempt: u32,
    /// The `cache_epoch` of the context this request carried.
    pub epoch_id: String,
    pub usage: Usage,
    /// Where the provider's own usage object was landed, once it was.
    ///
    /// [`Usage::raw`] is the object; this is the reference that makes it survive a
    /// restart. Both projections carry it as `providerRaw`, so a reader with the store
    /// can re-derive what the provider said instead of trusting only the fields this
    /// build happens to parse.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub provider_raw_ref: Option<BlobRef>,
    /// Set exactly when `usage` is not a measurement **and the endpoint served the
    /// request**: an estimate of a request that really ran without reporting its cost.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub estimated: Option<UsageEstimate>,
    /// Set exactly when `usage` is not a measurement **and no provider body arrived**
    /// (W8-BUDGET ①).
    ///
    /// This is a reservation against the token budget, not an estimate of anything
    /// served: it is charged so a refused request cannot make a turn free, and it is
    /// reported in its own number and its own list so a reader cannot mistake it for
    /// the cost of a request the provider answered. Never set together with
    /// [`RequestUsageRecord::estimated`].
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reserved: Option<UsageEstimate>,
    pub cache: CacheObservation,
    /// What this request's prompt was made of (AUTO-MODEL Task D).
    ///
    /// A split of the estimate the assembler charged, never a second usage account: it travels
    /// on the durable row and the `usage.query` row ([`RequestUsageRecord::to_event_block`]),
    /// and deliberately **not** on the context contract's `usage_request` artifact, which is a
    /// measurement ledger and would then publish an estimate beside its measurements.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub context_composition: Option<ContextComposition>,
    pub recorded_at: String,
}

impl RequestUsageRecord {
    pub(crate) fn for_request(
        request_id: &str,
        request_kind: RequestKind,
        epoch_id: &str,
        usage: Usage,
        attempt: u32,
        estimated: Option<UsageEstimate>,
        cache: CacheObservation,
    ) -> RequestUsageRecord {
        RequestUsageRecord {
            request_id: request_id.to_string(),
            request_kind,
            attempt: attempt.max(1),
            epoch_id: epoch_id.to_string(),
            usage,
            provider_raw_ref: None,
            estimated,
            reserved: None,
            cache,
            context_composition: None,
            recorded_at: now_rfc3339_millis(),
        }
    }

    /// Attaches what this request's prompt was made of.
    ///
    /// The measurement is taken in the same step, from the row's own usage: the composition
    /// states an estimate, and the moment the provider reported an input that estimate is
    /// superseded. One decision read twice, so the row cannot claim a measurement in one field
    /// and an estimate in another.
    pub fn with_context_composition(
        mut self,
        composition: ContextComposition,
    ) -> RequestUsageRecord {
        let measured = self.is_measured().then_some(self.usage.input_tokens);
        self.context_composition = Some(composition.with_measured(measured));
        self
    }

    /// Marks this row's charge as a **reservation** rather than an estimate: the
    /// endpoint never answered the request, so there is no served request to estimate
    /// (W8-BUDGET ①). Setting both is a defect, and the row says so by construction.
    pub fn with_reserved(mut self, reserved: UsageEstimate) -> RequestUsageRecord {
        debug_assert!(
            self.estimated.is_none(),
            "a row cannot both estimate a served request and reserve for an unserved one"
        );
        self.estimated = None;
        self.reserved = Some(reserved);
        self
    }

    /// Which charge this row carries, if any.
    pub fn charge(&self) -> Option<RequestAnswer> {
        match (&self.estimated, &self.reserved) {
            (Some(_), _) => Some(RequestAnswer::Served),
            (_, Some(_)) => Some(RequestAnswer::NoAnswer),
            _ => None,
        }
    }

    /// Attaches the landed provider object. The reference is only ever built from a
    /// digest the blob store already fsynced, so this records a fact rather than a
    /// promise.
    pub fn with_provider_raw_ref(mut self, provider_raw_ref: BlobRef) -> RequestUsageRecord {
        self.provider_raw_ref = Some(provider_raw_ref);
        self
    }

    /// The `providerRaw` value: the landed object's reference, or the explicit null
    /// that says the provider sent no object. Never an inline object — the row's shape
    /// stays schema-checked instead of carrying an unvalidated blob of vendor fields.
    fn provider_raw_value(&self) -> Value {
        match &self.provider_raw_ref {
            Some(reference) => serde_json::to_value(reference).unwrap_or(Value::Null),
            None => Value::Null,
        }
    }

    pub fn is_measured(&self) -> bool {
        self.usage.is_measured()
    }

    /// The contract's usage id, distinct for each attempt of the logical request.
    ///
    /// The local part must stay inside `namespacedId`'s grammar, which admits a dot and
    /// not a second colon: `usage:t1-1.2`, never `usage:t1-1:2`.
    pub fn usage_id(&self) -> String {
        let request = self
            .request_id
            .strip_prefix("request:")
            .unwrap_or(&self.request_id);
        if self.attempt == 1 {
            format!("usage:{request}")
        } else {
            format!("usage:{request}.{}", self.attempt)
        }
    }

    /// The row projected onto `$defs.usageRequest` of `context.schema.json`.
    ///
    /// `accountingBasis` is the contract's constant `full_input`; `cachedInputTokens`
    /// is null when the provider did not report cache detail, which the schema spells
    /// out rather than accepting a fabricated 0.
    pub fn to_contract_usage_request(&self, identity: &Identity) -> Value {
        let identity = identity.clone().with_request(&self.request_id);
        json!({
            "kind": "usage_request",
            "usageId": self.usage_id(),
            "identity": serde_json::to_value(&identity).unwrap_or(Value::Null),
            "epochId": self.epoch_id,
            "attempt": self.attempt,
            "requestKind": self.request_kind.as_str(),
            "usageSource": usage_source_name(self.usage.source),
            "accountingBasis": "full_input",
            "inputTokens": self.usage.input_tokens,
            "cachedInputTokens": self.usage.cached_input_tokens,
            "cacheWriteTokens": self.usage.cache_write_tokens,
            "outputTokens": self.usage.output_tokens,
            "reasoningTokens": self.usage.reasoning_tokens,
            "providerRaw": self.provider_raw_value(),
            "totalTokens": self.usage.input_tokens + self.usage.output_tokens,
            "missing": self.usage.missing.as_ref().map(|missing| json!({
                "reason": missing.reason,
                "estimatesRef": Value::Null,
            })),
            "recordedAt": self.recorded_at,
        })
    }

    /// The same facts in the shape the durable `model_message` event carries, so the
    /// event log holds the ledger and not just a turn total. `requestId` and `attempt`
    /// travel with the block: the same shape is embedded in `turn_terminal.usage`, where
    /// the row is no longer nested inside its own event and has to name itself.
    pub fn to_event_block(&self) -> Value {
        json!({
            "requestId": self.request_id,
            "attempt": self.attempt,
            "usageSource": usage_source_name(self.usage.source),
            "accountingBasis": "full_input",
            "epochId": self.epoch_id,
            "requestKind": self.request_kind.as_str(),
            "inputTokens": self.usage.input_tokens,
            "cachedInputTokens": self.usage.cached_input_tokens,
            "cacheWriteTokens": self.usage.cache_write_tokens,
            "outputTokens": self.usage.output_tokens,
            "reasoningTokens": self.usage.reasoning_tokens,
            "providerRaw": self.provider_raw_value(),
            "totalTokens": self.usage.input_tokens + self.usage.output_tokens,
            "missing": self.usage.missing.as_ref().map(|missing| json!({
                "reason": missing.reason,
            })),
            "cache": {
                "previousEpochId": self.cache.previous_epoch_id,
                "prefixEpochUnchanged": self.cache.prefix_epoch_unchanged,
                "previousCachedInputTokens": self.cache.previous_cached_input_tokens,
                "cachedDelta": self.cache.cached_delta,
                "hitRate": self.cache.hit_rate,
            },
            "estimated": self.estimated.as_ref().map(|estimate| json!({
                "estimatorVersion": estimate.estimator_version,
                "inputTokens": estimate.input_tokens,
                "outputTokens": estimate.output_tokens,
            })),
            "contextComposition": match &self.context_composition {
                Some(composition) => serde_json::to_value(composition).unwrap_or(Value::Null),
                None => Value::Null,
            },
        })
    }
}

pub fn usage_source_name(source: UsageSource) -> &'static str {
    match source {
        UsageSource::ProviderMissing => "provider_missing",
        UsageSource::ProviderReported => "provider_reported",
        UsageSource::ProviderStreamFinal => "provider_stream_final",
    }
}

/// A labelled, conservative charge for a request the provider did not report.
///
/// It charges the prompt this build itself tokenized plus the answer it actually
/// streamed, and never less than one token: a request that reached the endpoint spent
/// something, and charging 0 is exactly how a missing report used to make a turn free.
pub fn conservative_estimate(
    prompt_tokens: u64,
    outcome: Option<&ProviderOutcome>,
) -> UsageEstimate {
    let output_tokens = outcome
        .map(|outcome| {
            pet_context::estimate_tokens(&outcome.text)
                + pet_context::estimate_tokens(&outcome.reasoning)
        })
        .unwrap_or(0);
    UsageEstimate {
        estimator_version: USAGE_ESTIMATOR_VERSION.to_string(),
        input_tokens: prompt_tokens.max(1),
        output_tokens,
    }
}

/// The logical requests whose **latest** attempt still has no provider report
/// (contract rule L9). A missing attempt that a later attempt of the same request
/// superseded is not outstanding.
pub fn missing_usage_requests(rows: &[RequestUsageRecord]) -> Vec<String> {
    let mut latest: Vec<(&str, bool)> = Vec::new();
    for row in rows {
        let missing = !row.is_measured();
        match latest.iter_mut().find(|(id, _)| *id == row.request_id) {
            Some((_, state)) => *state = missing,
            None => latest.push((&row.request_id, missing)),
        }
    }
    let mut outstanding = Vec::new();
    for (id, missing) in latest {
        if missing {
            outstanding.push(id.to_string());
        }
    }
    outstanding
}

/// The logical requests whose **latest** attempt received no provider body at all
/// (W8-BUDGET ①). They are the ones whose charge is a reservation, not an estimate.
///
/// Same latest-attempt rule as [`missing_usage_requests`]: a refusal that a later
/// attempt of the same request replaced is not an outstanding reservation.
pub fn unanswered_requests(rows: &[RequestUsageRecord]) -> Vec<String> {
    let mut latest: Vec<(&str, bool)> = Vec::new();
    for row in rows {
        let unanswered = matches!(RequestAnswer::of(&row.usage), RequestAnswer::NoAnswer);
        match latest.iter_mut().find(|(id, _)| *id == row.request_id) {
            Some((_, state)) => *state = unanswered,
            None => latest.push((&row.request_id, unanswered)),
        }
    }
    let mut outstanding = Vec::new();
    for (id, unanswered) in latest {
        if unanswered {
            outstanding.push(id.to_string());
        }
    }
    outstanding
}

/// The turn's usage rollup, projected onto `$defs.usageRollup`.
///
/// It is a cache, not a fact: `authoritative` is the contract's constant false and
/// every number here is the sum of rows a reader can also sum.
pub fn usage_rollup(
    rows: &[RequestUsageRecord],
    identity: &Identity,
    turn_id: &str,
    usage_complete: bool,
    missing_request_ids: &[String],
) -> Value {
    let input_tokens: u64 = rows.iter().map(|row| row.usage.input_tokens).sum();
    let output_tokens: u64 = rows.iter().map(|row| row.usage.output_tokens).sum();
    let cached_input_tokens: Option<u64> = if rows
        .iter()
        .all(|row| row.usage.cached_input_tokens.is_some())
    {
        Some(
            rows.iter()
                .filter_map(|row| row.usage.cached_input_tokens)
                .sum(),
        )
    } else {
        None
    };
    let mut request_ids: Vec<&str> = rows.iter().map(|row| row.request_id.as_str()).collect();
    request_ids.sort_unstable();
    request_ids.dedup();
    json!({
        "kind": "usage_rollup",
        "rollupId": format!("rollup:{}-usage", suffix(turn_id)),
        "profileId": identity.profile_id,
        "scope": "turn",
        "scopeId": turn_id,
        "derivedFrom": rows.iter().map(RequestUsageRecord::usage_id).collect::<Vec<_>>(),
        "attemptCount": rows.len(),
        "requestCount": request_ids.len(),
        "supersededAttemptIds": superseded_attempt_ids(rows),
        "inputTokens": input_tokens,
        "cachedInputTokens": cached_input_tokens,
        "outputTokens": output_tokens,
        "totalTokens": input_tokens + output_tokens,
        "usageComplete": usage_complete,
        "missingRequestIds": missing_request_ids,
        "authoritative": false,
        "rebuildable": true,
        "rebuiltAt": now_rfc3339_millis(),
    })
}

/// Rows that were missing but whose request later got a provider report: they are
/// absent measurements that are no longer owed.
fn superseded_attempt_ids(rows: &[RequestUsageRecord]) -> Vec<String> {
    let mut superseded: Vec<String> = Vec::new();
    for (index, row) in rows.iter().enumerate() {
        if row.is_measured() {
            continue;
        }
        let superseded_later = rows[index + 1..]
            .iter()
            .any(|later| later.request_id == row.request_id && later.is_measured());
        if superseded_later {
            superseded.push(row.usage_id());
        }
    }
    superseded
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::{USAGE_MISSING_CANCELLED, USAGE_MISSING_PROVIDER_DID_NOT_REPORT};

    fn identity() -> Identity {
        Identity::new(
            "profile:test",
            "instance:usage",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn("turn:t1")
    }

    fn measured(
        request_id: &str,
        epoch: &str,
        input: u64,
        cached: Option<u64>,
    ) -> RequestUsageRecord {
        RequestUsageRecord::for_request(
            request_id,
            RequestKind::Planner,
            epoch,
            Usage::reported(input, 10).with_cached(cached),
            1,
            None,
            CacheObservation::default(),
        )
    }

    fn missing(request_id: &str, epoch: &str) -> RequestUsageRecord {
        RequestUsageRecord::for_request(
            request_id,
            RequestKind::Planner,
            epoch,
            Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
            1,
            Some(conservative_estimate(500, None)),
            CacheObservation::default(),
        )
    }

    fn landed_object(byte: char) -> BlobRef {
        BlobRef::from_digest(&format!("sha256:{}", byte.to_string().repeat(64)), 42, None)
    }

    /// Two requests under the same prefix epoch: the cached numbers are comparable and
    /// the delta is stated. A changed epoch invalidates that comparison.
    #[test]
    fn the_cache_comparison_needs_an_unchanged_prefix_epoch() {
        let first = measured("request:t1-1", "cache-epoch:aaa", 1_000, Some(400));
        let second = CacheObservation::observe(
            Some(&first),
            "cache-epoch:aaa",
            &Usage::reported(1_200, 10).with_cached(Some(900)),
        );
        assert!(second.prefix_epoch_unchanged);
        assert_eq!(second.previous_cached_input_tokens, Some(400));
        assert_eq!(second.cached_delta, Some(500));

        let invalidated = CacheObservation::observe(
            Some(&first),
            "cache-epoch:bbb",
            &Usage::reported(1_200, 10).with_cached(Some(900)),
        );
        assert!(!invalidated.prefix_epoch_unchanged);
        assert_eq!(
            invalidated.previous_epoch_id.as_deref(),
            Some("cache-epoch:aaa")
        );
        assert_eq!(
            invalidated.cached_delta, None,
            "a changed prefix is a legal invalidation, not a measured drop"
        );
        assert_eq!(invalidated.hit_rate, Some(0.75));
    }

    /// An unreported cache leaves both the delta and the rate unknown, and a reported
    /// zero is still a real observation.
    #[test]
    fn an_unreported_cache_is_unknown_rather_than_zero() {
        let first = measured("request:t1-1", "cache-epoch:aaa", 1_000, None);
        let second =
            CacheObservation::observe(Some(&first), "cache-epoch:aaa", &Usage::reported(1_200, 10));
        assert_eq!(second.cached_input_tokens, None);
        assert_eq!(second.cached_delta, None);
        assert_eq!(second.hit_rate, None);
    }

    #[test]
    fn a_missing_row_is_explicit_and_carries_a_labelled_estimate() {
        let row = missing("request:t1-1", "cache-epoch:aaa");
        assert!(!row.is_measured());
        assert_eq!(row.usage.source, UsageSource::ProviderMissing);
        let estimate = row.estimated.as_ref().expect("estimate");
        assert_eq!(estimate.estimator_version, USAGE_ESTIMATOR_VERSION);
        assert_eq!(estimate.input_tokens, 500);
        assert!(estimate.total() >= 1, "a request never cost nothing");
        let projected = row.to_contract_usage_request(&identity());
        assert_eq!(projected["usageSource"], "provider_missing");
        assert_eq!(projected["totalTokens"], 0);
        assert_eq!(projected["missing"]["reason"], "provider_did_not_report");
        assert_eq!(
            projected["providerRaw"],
            Value::Null,
            "a request with no report references no provider object"
        );
    }

    /// The row is the evidence: cache-write, the reasoning part of the output and the
    /// provider's own object all have to travel with it, or a restart cannot rebuild
    /// what was measured.
    #[test]
    fn the_row_persists_cache_write_reasoning_and_the_landed_provider_object() {
        let reference = landed_object('a');
        let row = RequestUsageRecord::for_request(
            "request:t1-1",
            RequestKind::Answer,
            "cache-epoch:aaa",
            Usage::reported(1_000, 50)
                .with_cached(Some(400))
                .with_cache_write(Some(250))
                .with_reasoning(Some(20))
                .with_raw(json!({"prompt_tokens": 1_000, "x_vendor_detail": {"kept": true}})),
            1,
            None,
            CacheObservation::default(),
        )
        .with_provider_raw_ref(reference.clone());

        let block = row.to_event_block();
        assert_eq!(block["cacheWriteTokens"], 250);
        assert_eq!(block["reasoningTokens"], 20);
        assert_eq!(block["cachedInputTokens"], 400);
        assert_eq!(block["providerRaw"]["digest"], reference.digest);
        assert_eq!(block["providerRaw"]["blobId"], reference.blob_id);
        assert_eq!(block["providerRaw"]["totalBytes"], 42);
        assert_eq!(block["providerRaw"]["durability"], "fsynced");

        let projected = row.to_contract_usage_request(&identity());
        assert_eq!(projected["cacheWriteTokens"], 250);
        assert_eq!(projected["reasoningTokens"], 20);
        assert_eq!(projected["providerRaw"]["digest"], reference.digest);
    }

    /// An object that was never landed is a stated null, never a silently missing key:
    /// a reader must be able to tell "no object" from "somebody dropped it".
    #[test]
    fn a_row_without_a_landed_object_states_null_instead_of_dropping_the_key() {
        let row = measured("request:t1-1", "cache-epoch:aaa", 1_000, Some(400));
        let block = row.to_event_block();
        assert_eq!(block["providerRaw"], Value::Null);
        assert!(
            block.get("providerRaw").is_some(),
            "the key is part of the row's shape even when it has nothing to point at"
        );
        let projected = row.to_contract_usage_request(&identity());
        assert_eq!(projected["providerRaw"], Value::Null);
        assert!(projected.get("providerRaw").is_some());
    }

    /// L9: a missing attempt that a later attempt of the same request superseded is not
    /// outstanding; one whose latest attempt is still missing is.
    #[test]
    fn completeness_only_counts_the_latest_attempt_of_each_request() {
        let mut rows = vec![
            missing("request:t1-1", "cache-epoch:aaa"),
            measured("request:t1-1", "cache-epoch:aaa", 100, Some(10)),
            missing("request:t1-2", "cache-epoch:aaa"),
        ];
        rows[1].attempt = 2;
        assert_eq!(
            missing_usage_requests(&rows),
            vec!["request:t1-2".to_string()]
        );
        let rollup = usage_rollup(
            &rows,
            &identity(),
            "turn:t1",
            false,
            &missing_usage_requests(&rows),
        );
        assert_eq!(rollup["attemptCount"], 3);
        assert_eq!(rollup["requestCount"], 2);
        assert_eq!(rollup["supersededAttemptIds"], json!(["usage:t1-1"]));
        assert_eq!(rollup["missingRequestIds"], json!(["request:t1-2"]));
        assert_eq!(rollup["authoritative"], false);
        assert_eq!(rollup["rebuildable"], true);
    }

    /// A retry's row needs its own id: `derivedFrom` names rows, so two attempts that
    /// shared one id would make the rollup unable to point at either. The id still has to
    /// satisfy `namespacedId`, which admits one colon and then dots — not a second colon.
    #[test]
    fn a_retry_usage_id_is_distinct_and_stays_a_namespaced_id() {
        let mut row = measured("request:t1-1", "cache-epoch:aaa", 100, Some(10));
        assert_eq!(row.usage_id(), "usage:t1-1");
        row.attempt = 2;
        assert_eq!(row.usage_id(), "usage:t1-1.2");
        assert_eq!(row.usage_id().matches(':').count(), 1);
    }

    /// The durable row is a `usageBlock`, a closed object (`additionalProperties: false`):
    /// a reservation is stated the way L6 requires — a `provider_missing` row with zero
    /// numbers and its own `missing.reason` — never by adding a key the schema does not
    /// carry. The reservation amount still lives on [`RequestUsageRecord::reserved`], where
    /// the report (not the event) reads it.
    #[test]
    fn a_reservation_row_uses_the_contract_shape_not_an_extra_key() {
        use pet_kernel::ports::USAGE_MISSING_HTTP_ERROR_NO_BODY;

        let row = RequestUsageRecord::for_request(
            "request:t1-4",
            RequestKind::Planner,
            "cache-epoch:aaa",
            Usage::missing(USAGE_MISSING_HTTP_ERROR_NO_BODY),
            1,
            None,
            CacheObservation::default(),
        )
        .with_reserved(conservative_estimate(500, None));

        let block = row.to_event_block();
        assert!(block.get("reserved").is_none(), "{block}");
        assert_eq!(block["usageSource"], "provider_missing");
        assert_eq!(block["inputTokens"], 0);
        assert_eq!(block["outputTokens"], 0);
        assert_eq!(block["totalTokens"], 0);
        assert_eq!(block["missing"]["reason"], "http_error_no_body");
        assert_eq!(block["estimated"], Value::Null);
        assert_eq!(
            row.reserved.as_ref().map(|charge| charge.input_tokens),
            Some(500)
        );
    }

    /// W8-BUDGET ①: the two absences are different facts, and the row says which one it
    /// carries. A served request that reported nothing is an estimate; a request the
    /// endpoint never answered is a reservation.
    #[test]
    fn an_absence_carries_either_an_estimate_or_a_reservation_never_both() {
        use pet_kernel::ports::USAGE_MISSING_HTTP_ERROR_NO_BODY;

        assert_eq!(
            RequestAnswer::of(&Usage::reported(10, 2)),
            RequestAnswer::Served
        );
        assert_eq!(
            RequestAnswer::of(&Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT)),
            RequestAnswer::Served,
            "the endpoint answered; only its usage report is missing"
        );
        assert_eq!(
            RequestAnswer::of(&Usage::missing(USAGE_MISSING_HTTP_ERROR_NO_BODY)),
            RequestAnswer::NoAnswer,
            "no body arrived, so there is nothing to estimate"
        );
        assert_eq!(
            RequestAnswer::of(&Usage::missing(USAGE_MISSING_CANCELLED)),
            RequestAnswer::NoAnswer
        );

        let served = missing("request:t1-1", "cache-epoch:aaa");
        assert!(served.estimated.is_some() && served.reserved.is_none());
        assert_eq!(served.charge(), Some(RequestAnswer::Served));

        let refused = RequestUsageRecord::for_request(
            "request:t1-2",
            RequestKind::Finalization,
            "cache-epoch:aaa",
            Usage::missing(USAGE_MISSING_HTTP_ERROR_NO_BODY),
            1,
            None,
            CacheObservation::default(),
        )
        .with_reserved(conservative_estimate(500, None));
        assert!(
            refused.estimated.is_none(),
            "a reservation is not an estimate of anything served"
        );
        assert_eq!(
            refused.charge(),
            Some(RequestAnswer::NoAnswer),
            "the charge states which kind it is"
        );
        let json = serde_json::to_value(&refused).expect("row serializes");
        assert_eq!(json["reserved"]["inputTokens"], 500);
        assert!(json.get("estimated").is_none() || json["estimated"].is_null());
        assert_eq!(
            unanswered_requests(std::slice::from_ref(&refused)),
            vec!["request:t1-2".to_string()]
        );
        // The contract's completeness list still names it: L9 counts a request with no
        // provider report as owed, and moving that basis is a contract change, not a
        // local decision (see the W8-BUDGET report).
        assert_eq!(
            missing_usage_requests(&[refused]),
            vec!["request:t1-2".to_string()]
        );
    }

    #[test]
    fn the_estimate_charges_the_prompt_and_never_zero() {
        let estimate = conservative_estimate(0, None);
        assert_eq!(estimate.input_tokens, 1);
        assert_eq!(estimate.total(), 1);
        let outcome = ProviderOutcome {
            finish_reason: pet_kernel::event::FinishReason::Length,
            usage: Usage::missing(USAGE_MISSING_CANCELLED),
            text: "abcdefgh".to_string(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            attempts: 1,
        };
        let estimate = conservative_estimate(1_000, Some(&outcome));
        assert_eq!(estimate.input_tokens, 1_000);
        assert_eq!(estimate.output_tokens, 2);
    }

    // -- the context composition on a row (AUTO-MODEL Task D) ------------------

    fn composition() -> ContextComposition {
        ContextComposition {
            estimator_version: pet_context::COMPOSITION_ESTIMATOR_VERSION.to_string(),
            window_tokens: 32_768,
            reserved_output_tokens: 4_096,
            system_prompt_tokens: 20,
            tool_schema_tokens: 12_000,
            tool_schema_basis: pet_context::ToolSchemaBasis::Attached,
            protocol_overhead_tokens: 16,
            prefix_tokens: 400,
            dynamic_tail_tokens: 120,
            extra_tokens: 0,
            estimated_input_tokens: 12_556,
            measured: None,
        }
    }

    /// A row that carries no composition states a **null**, never a missing key: a reader must
    /// be able to tell "this build did not describe the prompt" from "somebody dropped it".
    #[test]
    fn a_row_without_a_composition_states_null_instead_of_dropping_the_key() {
        let row = measured("request:t1-1", "cache-epoch:aaa", 1_000, None);
        let block = row.to_event_block();
        assert_eq!(block["contextComposition"], Value::Null);
        assert!(
            block.get("contextComposition").is_some(),
            "the key is part of the row's shape even when there is nothing to describe"
        );
    }

    /// A measured request's composition carries the provider's own input, and the estimate is
    /// left standing beside it: the two are separate facts and neither overwrites the other.
    #[test]
    fn a_measured_report_is_the_number_that_supersedes_the_estimate() {
        let row = measured("request:t1-1", "cache-epoch:aaa", 1_000, Some(400))
            .with_context_composition(composition());
        let block = row.to_event_block();
        assert_eq!(
            block["contextComposition"]["measured"]["inputTokens"],
            1_000
        );
        assert_eq!(
            block["contextComposition"]["estimatedInputTokens"], 12_556,
            "the estimate is still the estimate: a measurement does not rewrite arithmetic"
        );
        assert_eq!(
            block["inputTokens"], 1_000,
            "the row's own input stays the measurement"
        );
    }

    /// An unreported request keeps its estimate **out of** the measurement fields, and its
    /// composition claims no measurement at all: nothing was served that could have been
    /// counted, and an estimate is not a measurement of zero.
    #[test]
    fn an_unreported_request_states_no_measured_input_and_keeps_the_estimate_separate() {
        let row =
            missing("request:t1-1", "cache-epoch:aaa").with_context_composition(composition());
        let block = row.to_event_block();
        assert_eq!(block["contextComposition"]["measured"], Value::Null);
        assert_eq!(block["inputTokens"], 0);
        assert_eq!(block["totalTokens"], 0);
        assert_eq!(
            block["contextComposition"]["estimatedInputTokens"], 12_556,
            "the prompt was assembled and its size is known even though the report is not"
        );
    }

    /// An old row — written before the composition existed — still reads back as a row: the
    /// field is optional, so a stored ledger needs no migration.
    #[test]
    fn a_row_written_before_compositions_existed_still_reads_back() {
        let row = measured("request:t1-1", "cache-epoch:aaa", 1_000, Some(400));
        let mut value = serde_json::to_value(&row).expect("a row serializes");
        assert!(
            value.get("contextComposition").is_none(),
            "an unset composition is skipped on the value, which is what the field's own \
             absence looks like: {value}"
        );
        value
            .as_object_mut()
            .expect("a row is an object")
            .remove("contextComposition");
        let restored: RequestUsageRecord =
            serde_json::from_value(value).expect("an old row reads back");
        assert_eq!(restored.context_composition, None);
        assert_eq!(restored.usage.input_tokens, 1_000);
    }

    /// A request that never reached the wire — cancelled before the first usage, so its charge
    /// is a reservation and not an estimate of anything served — claims **no** measured input
    /// either. What it carries is the prompt that was assembled for it and never sent, and the
    /// row says so in both places that could say otherwise.
    #[test]
    fn a_request_that_never_went_out_claims_no_measured_input() {
        use pet_kernel::ports::USAGE_MISSING_CANCELLED;

        let row = RequestUsageRecord::for_request(
            "request:t1-3",
            RequestKind::Answer,
            "cache-epoch:aaa",
            Usage::missing(USAGE_MISSING_CANCELLED),
            1,
            None,
            CacheObservation::default(),
        )
        .with_reserved(conservative_estimate(900, None))
        .with_context_composition(composition());

        let block = row.to_event_block();
        assert_eq!(block["missing"]["reason"], "cancelled_before_first_usage");
        assert_eq!(
            block["contextComposition"]["measured"],
            Value::Null,
            "nothing was sent, so nothing can have been measured: {block}"
        );
        assert_eq!(row.usage.input_tokens, 0);
        assert_eq!(
            block["contextComposition"]["estimatedInputTokens"], 12_556,
            "the assembled prompt's size is still a fact about the request: {block}"
        );
    }
}
