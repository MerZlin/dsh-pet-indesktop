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
///
/// The name states the formula the values were produced by: the tag after `pet-loop-` is the
/// tag of [`pet_context::COMPOSITION_ESTIMATOR_VERSION`], and the arithmetic is
/// [`pet_context::estimate_tokens`] itself — an ASCII character bills one byte, every other
/// character [`pet_context::WIDE_CHAR_BYTES`], the two are summed, and the sum is divided once
/// and rounded up. Input is `pet_context::message_tokens` over the request's messages plus the
/// image parts the assembler prices separately; output is `estimate_tokens` over the text and the
/// reasoning the endpoint streamed. A test derives this name from the context layer's version, so
/// a formula upgrade fails here instead of leaving the name describing arithmetic the values no
/// longer use.
///
/// It used to read `pet-loop-bytes4-v1`, the name of the one-divisor formula that billed every
/// character at its UTF-8 length: a CJK character came out at three quarters of a token where the
/// class3 rate charges 1.25, so Chinese was undercharged by about 40%. Rows written before the
/// rename keep the string they were written with: the field says which formula produced the
/// number, and an old row is read as an old estimate. Nothing is migrated or re-derived in place.
pub const USAGE_ESTIMATOR_VERSION: &str = "pet-loop-class3-v1";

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

    /// Whether this request is one of the Round requests whose prompts extend each
    /// other. `compaction` and `finalization` change the tool table or append a nudge
    /// (and never carry the Round conversation prefix), so they are not comparable
    /// baselines for the next Round request.
    pub fn is_round(self) -> bool {
        matches!(self, RequestKind::Planner | RequestKind::Answer)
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

/// Coarse same-epoch classification threshold. A residual below this threshold
/// can include rewritten prompt tails as well as cache-block alignment; retain
/// the full residual in the request report for diagnosing smaller regressions.
pub const CACHE_MISS_TOLERANCE_TOKENS: u64 = 4096;

/// A coarse observation of why a request missed cached input, computed from the
/// reported numbers and the request's place in the ledger.
///
/// This is an observation label, not a server-side diagnosis: an unknown or
/// inconsistent report falls into `server_miss_or_unknown`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CacheMissKind {
    /// No measured usage or the provider reported no cache detail.
    CacheUnreported,
    /// A reported cache on the first comparable Round request of the turn.
    ColdStart,
    /// Same-epoch comparison does not apply because the cache epoch changed.
    EpochBreak,
    /// A non-Round request (compaction/finalization); it does not share the Round prefix.
    ShapeChange,
    /// Same epoch, and the miss fits within appended input plus the alignment tolerance.
    NormalAppend,
    /// Same epoch, but the miss exceeds normal appending/tolerance or cannot be computed.
    ServerMissOrUnknown,
}

/// What this turn can say about the provider's prompt cache for one request.
///
/// `hit_rate` is `None` unless the provider reported cached input: an unreported
/// cache is unknown, and reporting it as 0 % would be a fabricated observation. The
/// delta and miss classification are only stated when the prefix did not change,
/// because a changed epoch invalidates the comparison they imply.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CacheObservation {
    pub previous_epoch_id: Option<String>,
    pub prefix_epoch_unchanged: bool,
    pub cached_input_tokens: Option<u64>,
    pub previous_cached_input_tokens: Option<u64>,
    pub cached_delta: Option<i64>,
    pub hit_rate: Option<f64>,
    /// Full input of the previous comparable Round row (`None` when there is none or
    /// this request is not a Round request).
    pub previous_input_tokens: Option<u64>,
    /// `input - cached` when measured usage reported a cached count no larger than
    /// the input; `None` otherwise. A report with `cached > input` is inconsistent
    /// with L8 (cached is a subset of input), so this stays `None` rather than
    /// saturating to 0 and fabricating a full hit.
    pub cache_miss_tokens: Option<u64>,
    /// Report-only miss left after subtracting input growth across measured
    /// same-epoch rounds. Includes alignment and any loss of prefix reuse.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tail_break_tokens: Option<u64>,
    /// Why this request missed cached input, as an observation category.
    pub miss_kind: Option<CacheMissKind>,
}

impl CacheObservation {
    pub fn observe(
        previous: Option<&RequestUsageRecord>,
        epoch_id: &str,
        request_kind: RequestKind,
        usage: &Usage,
    ) -> CacheObservation {
        // Non-Round requests change the tool table or append a nudge, so they share
        // no comparable prefix with the Round ledger; they neither use nor become a
        // baseline (the caller supplies the previous Round row for Round requests).
        let comparable_previous = if request_kind.is_round() {
            previous
        } else {
            None
        };
        let previous_epoch_id = comparable_previous.map(|row| row.epoch_id.clone());
        let unchanged = previous_epoch_id.as_deref() == Some(epoch_id);
        let previous_cached = comparable_previous.and_then(|row| row.usage.cached_input_tokens);
        let cached_delta = match (unchanged, usage.cached_input_tokens, previous_cached) {
            (true, Some(current), Some(previous)) => Some(current as i64 - previous as i64),
            _ => None,
        };
        let previous_input_tokens = comparable_previous.map(|row| row.usage.input_tokens);
        let cache_miss_tokens = match usage.cached_input_tokens {
            Some(cached) if usage.is_measured() && cached <= usage.input_tokens => {
                Some(usage.input_tokens - cached)
            }
            _ => None,
        };
        let residual =
            cache_miss_tokens
                .zip(previous_input_tokens)
                .map(|(miss, previous_input)| {
                    let appended = usage.input_tokens.saturating_sub(previous_input);
                    miss.saturating_sub(appended)
                });
        let tail_break_tokens = residual.filter(|_| {
            unchanged
                && comparable_previous
                    .is_some_and(|row| row.request_kind.is_round() && row.is_measured())
        });
        let miss_kind = if !usage.is_measured() || usage.cached_input_tokens.is_none() {
            CacheMissKind::CacheUnreported
        } else if !request_kind.is_round() {
            CacheMissKind::ShapeChange
        } else if comparable_previous.is_none() {
            CacheMissKind::ColdStart
        } else if !unchanged {
            CacheMissKind::EpochBreak
        } else if residual.is_some_and(|tokens| tokens <= CACHE_MISS_TOLERANCE_TOKENS) {
            CacheMissKind::NormalAppend
        } else {
            CacheMissKind::ServerMissOrUnknown
        };
        CacheObservation {
            previous_epoch_id,
            prefix_epoch_unchanged: unchanged,
            cached_input_tokens: usage.cached_input_tokens,
            previous_cached_input_tokens: previous_cached,
            cached_delta,
            hit_rate: usage.hit_rate(),
            previous_input_tokens,
            cache_miss_tokens,
            tail_break_tokens,
            miss_kind: Some(miss_kind),
        }
    }
}

/// The previous comparable Round row in a ledger, if any. The single definition of
/// the Round baseline: both the live booking path and the interrupted-turn snapshot
/// use it.
pub fn previous_round_usage(rows: &[RequestUsageRecord]) -> Option<&RequestUsageRecord> {
    rows.iter().rev().find(|row| row.request_kind.is_round())
}

/// The wire spellings of [`RequestShape::shape_changes`]. One place, so the producer,
/// the schema and the tests cannot drift apart.
pub mod shape_change {
    pub const REASONING_DISABLED: &str = "reasoning_disabled";
    pub const REASONING_ENABLED: &str = "reasoning_enabled";
    pub const TOOLS_WITHHELD: &str = "tools_withheld";
    pub const TOOLS_RESTORED: &str = "tools_restored";
}

/// What shape a request had on the wire, so a cache miss can be read against the
/// request that caused it.
///
/// `intent` keeps the raw request intent (`round`, `parent_wrap_up`, `finalization`,
/// `checkpoint`, `summary`), where `requestKind` merges the recovery shapes into the
/// contract's four kinds. `reasoning_enabled` and `tools_offered` are `None` when the
/// producer did not know them (the interrupted-turn backfill has no communication
/// facts). `shape_changes` names how a Round request differs from the previous Round
/// row; non-Round requests and first Round requests carry an empty list.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RequestShape {
    pub intent: String,
    pub reasoning_enabled: Option<bool>,
    pub tools_offered: Option<bool>,
    pub shape_changes: Vec<String>,
}

impl RequestShape {
    /// Records this request's shape. The change list is computed here and nowhere else:
    /// a Round request compares `(reasoning_enabled, tools_offered)` with the previous
    /// Round row's recorded shape, and a dimension either side leaves unknown produces
    /// no claim.
    pub fn observe(
        intent: &str,
        is_round: bool,
        reasoning_enabled: Option<bool>,
        tools_offered: Option<bool>,
        previous: Option<&RequestUsageRecord>,
    ) -> RequestShape {
        let mut shape_changes = Vec::new();
        if is_round {
            let previous_shape = previous
                .filter(|row| row.request_kind.is_round())
                .and_then(|row| row.request_shape.as_ref());
            if let Some(previous_shape) = previous_shape {
                if let (Some(before), Some(now)) =
                    (previous_shape.reasoning_enabled, reasoning_enabled)
                {
                    if before != now {
                        shape_changes.push(if now {
                            shape_change::REASONING_ENABLED.to_string()
                        } else {
                            shape_change::REASONING_DISABLED.to_string()
                        });
                    }
                }
                if let (Some(before), Some(now)) = (previous_shape.tools_offered, tools_offered) {
                    if before != now {
                        shape_changes.push(if now {
                            shape_change::TOOLS_RESTORED.to_string()
                        } else {
                            shape_change::TOOLS_WITHHELD.to_string()
                        });
                    }
                }
            }
        }
        RequestShape {
            intent: intent.to_string(),
            reasoning_enabled,
            tools_offered,
            shape_changes,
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
    /// What shape this request had on the wire (intent, reasoning/tools offer and how a
    /// Round request differs from the previous Round row). Additive and optional: rows
    /// written before it existed read back as `None` with no migration.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub request_shape: Option<RequestShape>,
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
            request_shape: None,
            recorded_at: now_rfc3339_millis(),
        }
    }

    /// Attaches what shape this request had on the wire.
    pub fn with_request_shape(mut self, shape: RequestShape) -> RequestUsageRecord {
        self.request_shape = Some(shape);
        self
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
                "previousInputTokens": self.cache.previous_input_tokens,
                "cacheMissTokens": self.cache.cache_miss_tokens,
                "missKind": self.cache.miss_kind,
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
            "requestShape": match &self.request_shape {
                Some(shape) => serde_json::to_value(shape).unwrap_or(Value::Null),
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
/// It charges the prompt this build itself estimated (the formula [`USAGE_ESTIMATOR_VERSION`]
/// names) plus the answer it actually streamed, and never less than one token: a request that
/// reached the endpoint spent something, and charging 0 is exactly how a missing report used to
/// make a turn free.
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
            RequestKind::Planner,
            &Usage::reported(1_200, 10).with_cached(Some(900)),
        );
        assert!(second.prefix_epoch_unchanged);
        assert_eq!(second.previous_cached_input_tokens, Some(400));
        assert_eq!(second.cached_delta, Some(500));

        let invalidated = CacheObservation::observe(
            Some(&first),
            "cache-epoch:bbb",
            RequestKind::Planner,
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
        let second = CacheObservation::observe(
            Some(&first),
            "cache-epoch:aaa",
            RequestKind::Planner,
            &Usage::reported(1_200, 10),
        );
        assert_eq!(second.cached_input_tokens, None);
        assert_eq!(second.cached_delta, None);
        assert_eq!(second.hit_rate, None);
        assert_eq!(second.cache_miss_tokens, None);
        assert_eq!(second.miss_kind, Some(CacheMissKind::CacheUnreported));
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

        // The output side is the class3 estimate, not a UTF-8 length over four: a CJK character
        // bills five bytes, so two of them are three tokens (10 ÷ 4, rounded up) where their six
        // UTF-8 bytes would have said two. If this ever reads 2 again, the version name above is
        // describing a formula the values no longer use.
        let cjk = ProviderOutcome {
            text: "中文".to_string(),
            ..outcome.clone()
        };
        assert_eq!(conservative_estimate(1_000, Some(&cjk)).output_tokens, 3);
    }

    /// The formula tag out of a version string: `pet-context-class3-v1` says `class3`.
    ///
    /// The revision is the last `-vN` segment; the tag is the one before it. Parsed rather than
    /// restated so this crate never holds a second copy of the formula's name.
    fn formula_tag(version: &str) -> &str {
        let (named, revision) = version
            .rsplit_once('-')
            .unwrap_or_else(|| panic!("a version states a revision: {version}"));
        let numbered = revision
            .strip_prefix('v')
            .is_some_and(|n| !n.is_empty() && n.chars().all(|c| c.is_ascii_digit()));
        assert!(numbered, "the revision is `v` and a number: {version}");
        named
            .rsplit_once('-')
            .map(|(_, tag)| tag)
            .unwrap_or_else(|| panic!("a version names a formula: {version}"))
    }

    /// The version names the formula, not a hope, and it does so in **one** place: this crate's
    /// string is derived from the context layer's own version, so a formula upgrade over there
    /// fails here instead of leaving this crate charging one formula under another formula's
    /// name. The error names the single fact to change: this constant, together with the
    /// estimator.
    #[test]
    fn the_estimator_version_carries_the_formula_tag_it_charges_with() {
        let expected = format!(
            "pet-loop-{}-v1",
            formula_tag(pet_context::COMPOSITION_ESTIMATOR_VERSION)
        );
        assert_eq!(
            USAGE_ESTIMATOR_VERSION,
            expected.as_str(),
            "the charge and the composition name different formulas: `USAGE_ESTIMATOR_VERSION` \
             is the only place this crate states the formula's name, so it is the one to move"
        );
    }

    /// The charge is the formula the version names, in every character class: the same strings
    /// through [`pet_context::estimate_tokens`] and through the charge bill the same. A local
    /// re-implementation of the arithmetic would pass every numeric test this module already
    /// has while diverging from the layer that defines the formula.
    #[test]
    fn the_charge_and_the_composition_share_one_arithmetic() {
        let streamed = ProviderOutcome {
            finish_reason: pet_kernel::event::FinishReason::Stop,
            usage: Usage::missing(USAGE_MISSING_CANCELLED),
            text: String::new(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            attempts: 1,
        };
        // ASCII, wide characters, both classes in one string, and nothing at all.
        for (text, reasoning) in [("abc", ""), ("中文", ""), ("a中", "bc"), ("", "")] {
            let outcome = ProviderOutcome {
                text: text.to_string(),
                reasoning: reasoning.to_string(),
                ..streamed.clone()
            };
            assert_eq!(
                conservative_estimate(1, Some(&outcome)).output_tokens,
                pet_context::estimate_tokens(text) + pet_context::estimate_tokens(reasoning),
                "the charge must be pet_context::estimate_tokens itself: text {text:?}, \
                 reasoning {reasoning:?}"
            );
        }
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

    // -- cache miss classification ------------------------------------------

    fn row_of_kind(
        request_id: &str,
        kind: RequestKind,
        epoch: &str,
        input: u64,
        cached: Option<u64>,
    ) -> RequestUsageRecord {
        let mut row = measured(request_id, epoch, input, cached);
        row.request_kind = kind;
        row
    }

    fn observed(
        previous: Option<&RequestUsageRecord>,
        kind: RequestKind,
        epoch: &str,
        input: u64,
        cached: Option<u64>,
    ) -> CacheObservation {
        CacheObservation::observe(
            previous,
            epoch,
            kind,
            &Usage::reported(input, 10).with_cached(cached),
        )
    }

    #[test]
    fn stable_rounds_keep_tail_break_within_one_cache_block() {
        let mut rows = Vec::new();
        // Recorded input / cached input pairs for a simulated 128-token block cache.
        for (id, input, cached, expected) in [
            ("request:1", 10_000, 0, None),
            ("request:2", 10_367, 9_984, Some(16)),
            ("request:3", 10_880, 10_240, Some(127)),
            ("request:4", 11_090, 10_752, Some(128)),
            ("request:5", 11_600, 11_136, Some(0)),
        ] {
            let mut row = measured(id, "epoch", input, Some(cached));
            row.cache = CacheObservation::observe(
                previous_round_usage(&rows),
                "epoch",
                row.request_kind,
                &row.usage,
            );
            let report = serde_json::to_value(&row).unwrap();
            let tail = report["cache"]["tailBreakTokens"].as_u64();
            assert_eq!(tail, expected, "{id}");
            if !rows.is_empty() {
                assert!(tail.unwrap() <= 128, "{id}");
            }
            rows.push(row);
        }
    }

    #[test]
    fn tail_break_survives_normal_append_but_requires_comparable_measurements() {
        let first = measured("request:1", "epoch", 10_000, None);
        for residual in [258, 441, 556] {
            let cache = observed(
                Some(&first),
                RequestKind::Answer,
                "epoch",
                12_000,
                Some(10_000 - residual),
            );
            assert_eq!(cache.miss_kind, Some(CacheMissKind::NormalAppend));
            assert_eq!(json!(cache)["tailBreakTokens"], residual);
        }
        let absent = missing("request:missing", "epoch");
        for cache in [
            observed(
                Some(&absent),
                RequestKind::Planner,
                "epoch",
                12_000,
                Some(0),
            ),
            observed(
                Some(&first),
                RequestKind::Planner,
                "changed",
                12_000,
                Some(0),
            ),
            observed(
                Some(&first),
                RequestKind::Finalization,
                "epoch",
                12_000,
                Some(0),
            ),
            observed(Some(&first), RequestKind::Planner, "epoch", 12_000, None),
            observed(
                Some(&first),
                RequestKind::Planner,
                "epoch",
                12_000,
                Some(12_001),
            ),
        ] {
            assert!(json!(cache).get("tailBreakTokens").is_none());
        }
    }

    #[test]
    fn a_first_comparable_request_is_a_cold_start() {
        let cold = observed(
            None,
            RequestKind::Planner,
            "cache-epoch:aaa",
            16_400,
            Some(0),
        );
        assert_eq!(cold.miss_kind, Some(CacheMissKind::ColdStart));
        assert_eq!(cold.previous_input_tokens, None);
        assert_eq!(cold.cache_miss_tokens, Some(16_400));
        assert_eq!(cold.previous_epoch_id, None);
    }

    #[test]
    fn a_changed_epoch_is_an_epoch_break_not_a_miss_score() {
        let first = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        let changed = observed(
            Some(&first),
            RequestKind::Planner,
            "cache-epoch:bbb",
            12_000,
            Some(500),
        );
        assert_eq!(changed.miss_kind, Some(CacheMissKind::EpochBreak));
        assert_eq!(changed.previous_input_tokens, Some(10_000));
        assert_eq!(changed.cache_miss_tokens, Some(11_500));
        assert!(!changed.prefix_epoch_unchanged);
        assert_eq!(changed.cached_delta, None);
    }

    #[test]
    fn same_epoch_misses_within_append_plus_alignment_tolerance_are_normal_append() {
        let first = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        // 2_000 tokens were appended; the other 761 remain visible even when
        // the coarse label accepts this as normal growth.
        let aligned = observed(
            Some(&first),
            RequestKind::Planner,
            "cache-epoch:aaa",
            12_000,
            Some(12_000 - 2_761),
        );
        assert_eq!(aligned.cache_miss_tokens, Some(2_761));
        assert_eq!(aligned.previous_input_tokens, Some(10_000));
        assert_eq!(aligned.miss_kind, Some(CacheMissKind::NormalAppend));

        // Exactly at the tolerance boundary stays normal; one token beyond does not.
        let appended = 2_000u64;
        let at_limit = observed(
            Some(&first),
            RequestKind::Planner,
            "cache-epoch:aaa",
            12_000,
            Some(12_000 - (appended + CACHE_MISS_TOLERANCE_TOKENS)),
        );
        assert_eq!(at_limit.miss_kind, Some(CacheMissKind::NormalAppend));
        let beyond = observed(
            Some(&first),
            RequestKind::Planner,
            "cache-epoch:aaa",
            12_000,
            Some(12_000 - (appended + CACHE_MISS_TOLERANCE_TOKENS + 1)),
        );
        assert_eq!(beyond.miss_kind, Some(CacheMissKind::ServerMissOrUnknown));
    }

    #[test]
    fn a_large_appended_output_is_still_a_normal_append() {
        let first = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        // A 31k-token reasoning block became the next request's appended content.
        let next = observed(
            Some(&first),
            RequestKind::Planner,
            "cache-epoch:aaa",
            41_000,
            Some(9_000),
        );
        assert_eq!(next.cache_miss_tokens, Some(32_000));
        assert_eq!(next.miss_kind, Some(CacheMissKind::NormalAppend));
    }

    #[test]
    fn a_same_epoch_miss_beyond_append_and_tolerance_is_server_miss_or_unknown() {
        let first = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        let missed = observed(
            Some(&first),
            RequestKind::Answer,
            "cache-epoch:aaa",
            12_000,
            Some(1_000),
        );
        assert_eq!(missed.cache_miss_tokens, Some(11_000));
        assert_eq!(missed.miss_kind, Some(CacheMissKind::ServerMissOrUnknown));
    }

    #[test]
    fn an_inconsistent_cached_count_leaves_the_miss_unknown() {
        let first = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        let inconsistent = observed(
            Some(&first),
            RequestKind::Planner,
            "cache-epoch:aaa",
            12_000,
            Some(13_000),
        );
        assert_eq!(
            inconsistent.cache_miss_tokens, None,
            "cached > input is inconsistent with L8; it must not saturate to a full hit"
        );
        assert_eq!(
            inconsistent.miss_kind,
            Some(CacheMissKind::ServerMissOrUnknown)
        );
    }

    #[test]
    fn an_unmeasured_request_has_no_miss_measurement() {
        let previous = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        let missing_usage = CacheObservation::observe(
            Some(&previous),
            "cache-epoch:aaa",
            RequestKind::Planner,
            &Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
        );
        assert_eq!(missing_usage.cache_miss_tokens, None);
        assert_eq!(
            missing_usage.miss_kind,
            Some(CacheMissKind::CacheUnreported)
        );
    }

    #[test]
    fn a_non_round_request_is_a_shape_change_and_never_steals_the_round_baseline() {
        let planner = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        let finalization = row_of_kind(
            "request:t1-2",
            RequestKind::Finalization,
            "cache-epoch:aaa",
            5_000,
            Some(100),
        );
        let shape = observed(
            Some(&planner),
            RequestKind::Finalization,
            "cache-epoch:aaa",
            5_000,
            Some(100),
        );
        assert_eq!(shape.miss_kind, Some(CacheMissKind::ShapeChange));
        assert_eq!(shape.cache_miss_tokens, Some(4_900));
        assert_eq!(
            shape.previous_input_tokens, None,
            "a non-Round row has no comparable Round baseline"
        );
        assert_eq!(shape.previous_epoch_id, None);
        assert!(!shape.prefix_epoch_unchanged);

        let compaction = row_of_kind(
            "request:t1-3",
            RequestKind::Compaction,
            "cache-epoch:aaa",
            30_000,
            Some(1_000),
        );
        let rows = vec![planner.clone(), finalization, compaction];
        let baseline = previous_round_usage(&rows).expect("the planner is the baseline");
        assert_eq!(baseline.request_id, planner.request_id);
        assert_eq!(baseline.request_kind, RequestKind::Planner);

        // The next Round request is compared against the planner, not the compaction
        // that was booked in between.
        let next_round = observed(
            Some(baseline),
            RequestKind::Answer,
            "cache-epoch:aaa",
            12_000,
            Some(8_239),
        );
        assert_eq!(next_round.previous_input_tokens, Some(10_000));
        assert_eq!(next_round.cache_miss_tokens, Some(3_761));
        assert_eq!(next_round.miss_kind, Some(CacheMissKind::NormalAppend));
    }

    #[test]
    fn the_event_block_carries_the_miss_classification_and_old_rows_still_read_back() {
        let first = row_of_kind(
            "request:t1-1",
            RequestKind::Planner,
            "cache-epoch:aaa",
            10_000,
            Some(9_000),
        );
        let cache = observed(
            Some(&first),
            RequestKind::Planner,
            "cache-epoch:aaa",
            12_000,
            Some(9_239),
        );
        let row = RequestUsageRecord::for_request(
            "request:t1-2",
            RequestKind::Planner,
            "cache-epoch:aaa",
            Usage::reported(12_000, 10).with_cached(Some(9_239)),
            1,
            None,
            cache,
        );
        let block = row.to_event_block();
        assert_eq!(block["cache"]["previousInputTokens"], 10_000);
        assert_eq!(block["cache"]["cacheMissTokens"], 2_761);
        assert_eq!(block["cache"]["missKind"], "normal_append");
        assert!(
            row.to_contract_usage_request(&identity())
                .get("cache")
                .is_none(),
            "the contract usage_request stays a measurement ledger"
        );

        let mut serialized = serde_json::to_value(&row).expect("row serializes");
        let cache = serialized
            .get_mut("cache")
            .and_then(Value::as_object_mut)
            .expect("cache is an object");
        assert_eq!(cache.remove("tailBreakTokens"), Some(json!(761)));
        for key in ["previousInputTokens", "cacheMissTokens", "missKind"] {
            cache.remove(key);
        }
        let restored: RequestUsageRecord =
            serde_json::from_value(serialized).expect("an old row reads back");
        assert_eq!(restored.cache.previous_input_tokens, None);
        assert_eq!(restored.cache.cache_miss_tokens, None);
        assert_eq!(restored.cache.miss_kind, None);
        assert_eq!(restored.cache.cached_input_tokens, Some(9_239));
    }

    // -- request shape telemetry -------------------------------------------

    fn shaped(
        request_id: &str,
        kind: RequestKind,
        intent: &str,
        reasoning_enabled: Option<bool>,
        tools_offered: Option<bool>,
        previous: Option<&RequestUsageRecord>,
    ) -> RequestUsageRecord {
        let shape = RequestShape::observe(
            intent,
            kind.is_round(),
            reasoning_enabled,
            tools_offered,
            previous,
        );
        row_of_kind(request_id, kind, "cache-epoch:aaa", 1_000, Some(500)).with_request_shape(shape)
    }

    #[test]
    fn a_first_round_request_and_an_unchanged_round_state_no_shape_change() {
        let first = shaped(
            "request:t1-1",
            RequestKind::Planner,
            "round",
            Some(true),
            Some(true),
            None,
        );
        let shape = first.request_shape.as_ref().expect("shape");
        assert_eq!(shape.intent, "round");
        assert_eq!(shape.reasoning_enabled, Some(true));
        assert_eq!(shape.tools_offered, Some(true));
        assert!(shape.shape_changes.is_empty());

        let same = shaped(
            "request:t1-2",
            RequestKind::Answer,
            "round",
            Some(true),
            Some(true),
            Some(&first),
        );
        assert!(same
            .request_shape
            .as_ref()
            .expect("shape")
            .shape_changes
            .is_empty());
    }

    #[test]
    fn a_reasoning_disabled_retry_names_its_change_from_the_previous_round() {
        let first = shaped(
            "request:t1-1",
            RequestKind::Planner,
            "round",
            Some(true),
            Some(true),
            None,
        );
        let retry = shaped(
            "request:t1-1",
            RequestKind::Planner,
            "round",
            Some(false),
            Some(true),
            Some(&first),
        );
        assert_eq!(
            retry.request_shape.as_ref().expect("shape").shape_changes,
            vec![shape_change::REASONING_DISABLED.to_string()]
        );

        let reenabled = shaped(
            "request:t1-2",
            RequestKind::Planner,
            "round",
            Some(true),
            Some(true),
            Some(&retry),
        );
        assert_eq!(
            reenabled
                .request_shape
                .as_ref()
                .expect("shape")
                .shape_changes,
            vec![shape_change::REASONING_ENABLED.to_string()]
        );

        let withheld = shaped(
            "request:t1-3",
            RequestKind::Answer,
            "round",
            Some(true),
            Some(false),
            Some(&reenabled),
        );
        assert_eq!(
            withheld
                .request_shape
                .as_ref()
                .expect("shape")
                .shape_changes,
            vec![shape_change::TOOLS_WITHHELD.to_string()]
        );
    }

    #[test]
    fn non_round_requests_keep_their_raw_intent_and_never_pollute_the_round_baseline() {
        let planner = shaped(
            "request:t1-1",
            RequestKind::Planner,
            "round",
            Some(true),
            Some(true),
            None,
        );
        let finalization = shaped(
            "request:t1-2",
            RequestKind::Finalization,
            "parent_wrap_up",
            Some(true),
            Some(false),
            Some(&planner),
        );
        let checkpoint = shaped(
            "request:t1-3",
            RequestKind::Finalization,
            "checkpoint",
            Some(true),
            Some(false),
            Some(&planner),
        );
        let summary = shaped(
            "request:t1-4",
            RequestKind::Compaction,
            "summary",
            Some(true),
            Some(false),
            Some(&planner),
        );
        for (row, intent) in [
            (&finalization, "parent_wrap_up"),
            (&checkpoint, "checkpoint"),
            (&summary, "summary"),
        ] {
            let shape = row.request_shape.as_ref().expect("shape");
            assert_eq!(shape.intent, intent);
            assert!(
                shape.shape_changes.is_empty(),
                "a non-Round request has no Round shape baseline: {shape:?}"
            );
        }

        // The non-Round rows sit between two Rounds in one ledger and never become the
        // previous Round row; the next Round compares with the planner and sees no change.
        let rows = vec![planner.clone(), finalization, checkpoint, summary];
        let baseline = previous_round_usage(&rows).expect("the planner is the baseline");
        assert_eq!(baseline.request_id, planner.request_id);
        let next_round = shaped(
            "request:t1-5",
            RequestKind::Answer,
            "round",
            Some(true),
            Some(true),
            Some(baseline),
        );
        assert!(next_round
            .request_shape
            .as_ref()
            .expect("shape")
            .shape_changes
            .is_empty());
    }

    #[test]
    fn an_unknown_shape_claims_no_change_and_states_null_in_the_event_block() {
        let previous = shaped(
            "request:t1-1",
            RequestKind::Planner,
            "round",
            Some(true),
            Some(true),
            None,
        );
        let backfilled = shaped(
            "request:t1-2",
            RequestKind::Planner,
            "round",
            None,
            None,
            Some(&previous),
        );
        let shape = backfilled.request_shape.as_ref().expect("shape");
        assert_eq!(shape.reasoning_enabled, None);
        assert_eq!(shape.tools_offered, None);
        assert!(shape.shape_changes.is_empty());
        let block = backfilled.to_event_block();
        assert_eq!(block["requestShape"]["intent"], "round");
        assert_eq!(block["requestShape"]["reasoningEnabled"], Value::Null);
        assert_eq!(block["requestShape"]["toolsOffered"], Value::Null);
        assert_eq!(block["requestShape"]["shapeChanges"], json!([]));
        assert!(
            backfilled
                .to_contract_usage_request(&identity())
                .get("requestShape")
                .is_none(),
            "the contract usage_request stays a measurement ledger"
        );
    }

    #[test]
    fn the_event_block_carries_the_request_shape_and_old_rows_still_read_back() {
        let row = shaped(
            "request:t1-1",
            RequestKind::Planner,
            "round",
            Some(false),
            Some(true),
            None,
        );
        let block = row.to_event_block();
        assert_eq!(block["requestShape"]["intent"], "round");
        assert_eq!(block["requestShape"]["reasoningEnabled"], false);
        assert_eq!(block["requestShape"]["toolsOffered"], true);
        assert_eq!(block["requestShape"]["shapeChanges"], json!([]));

        let mut serialized = serde_json::to_value(&row).expect("row serializes");
        serialized
            .as_object_mut()
            .expect("row is an object")
            .remove("requestShape");
        let restored: RequestUsageRecord =
            serde_json::from_value(serialized).expect("an old row reads back");
        assert_eq!(restored.request_shape, None);
        assert_eq!(restored.to_event_block()["requestShape"], Value::Null);
    }
}
