//! The signature channel: vendor-private replay material, recorded and handed back.
//!
//! A thinking endpoint does not only answer — it hands back a **signature** for the
//! reasoning that produced the answer. The bytes are opaque: the harness never parses
//! them, never shows them to the model, and cannot carry them to another vendor. They are
//! only useful for one thing, and the next request is the only place that thing happens: a
//! tool continuation must hand the same blocks back verbatim, or the endpoint refuses to
//! continue.
//!
//! `pet_kernel::Block::OpaqueSignature` is the durable shape of that fact (`portable:
//! false`, a `providerScope`, a `replayPolicy`). Until this module existed nothing ever
//! *produced* one: the adapters decoded thinking text and dropped the signature on the
//! floor, so the record could only ever be written by inventing it. What lives here is the
//! producer and the replay decision:
//!
//! * [`ReplayStore::record`] turns one signature the response actually carried into a
//!   `Block::OpaqueSignature` whose `opaqueDigest` is the digest of the exact bytes the
//!   vendor sent, so a reader can re-hash and check;
//! * [`ReplayStore::plan`] answers, for the request about to be built, which records may
//!   be replayed — and, for every record that may not, why. A scope that differs from the
//!   recorded one is never replayed: that is the `replayPolicy` the contract pins, and a
//!   signature sent to a vendor that did not mint it is a payload that vendor cannot
//!   interpret.
//!
//! What is deliberately **not** here: which block of which protocol a signature belongs
//! to. The Messages adapter replays a `thinking` block beside the text it signs, the
//! GenerateContent adapter puts a `thoughtSignature` on the `functionCall` part; those are
//! properties of a protocol, so each adapter places its own. This module only decides
//! *whether* the material may travel.
//!
//! ## A signature that never arrived is never recorded
//!
//! There is no default, no placeholder and no "portable" fallback. An endpoint that
//! answers without a signature leaves this store empty, and the next request then carries
//! no signature block — which is exactly what the endpoint that produced it expects.

use std::fmt;
use std::sync::Mutex;

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{BlobRef, Block, ProviderScope};

/// The one replay policy this build implements, spelled as `contracts/events.schema.json`
/// spells it (`$defs.opaqueSignatureBlock.replayPolicy` is a `const`).
///
/// Not a free-form note: a policy string that no reader understands would let a signature
/// travel wherever the writer felt like it.
pub const REPLAY_POLICY_NEVER_ACROSS_PROVIDER: &str = "never_replay_across_provider";

/// How the vendor spelled the signature, which is also how it must be handed back.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SignatureShape {
    /// Messages: a `thinking` block's `signature`. Replayed beside the thinking text it
    /// signs, because the two are one block on that wire.
    ThinkingSignature {
        /// The signature exactly as the endpoint sent it.
        signature: String,
    },
    /// Messages: a `redacted_thinking` block's `data` — reasoning the endpoint withheld
    /// from the reader but still requires back. It signs nothing the harness can see, so
    /// it replays as a whole block of its own.
    RedactedThinking {
        /// The encrypted payload exactly as the endpoint sent it.
        data: String,
    },
    /// GenerateContent: a part's `thoughtSignature`. It travels on the `functionCall` part
    /// it came with; a continuation that drops it is refused by the endpoint.
    ThoughtSignature {
        /// The signature exactly as the endpoint sent it.
        signature: String,
    },
}

impl SignatureShape {
    /// The bytes the endpoint sent, which are the bytes that get replayed.
    pub fn material(&self) -> &str {
        match self {
            SignatureShape::ThinkingSignature { signature } => signature,
            SignatureShape::RedactedThinking { data } => data,
            SignatureShape::ThoughtSignature { signature } => signature,
        }
    }

    /// The name this shape has in a record, so "which kind of signature was withheld" is a
    /// fact a report can print rather than a description someone re-derives.
    pub fn label(&self) -> &'static str {
        match self {
            SignatureShape::ThinkingSignature { .. } => "thinking_signature",
            SignatureShape::RedactedThinking { .. } => "redacted_thinking",
            SignatureShape::ThoughtSignature { .. } => "thought_signature",
        }
    }
}

/// One signature as it arrived, with the record built from it.
///
/// `reasoning` is the thinking **text** the signature signs, when the response carried any.
/// It is kept beside the opaque bytes rather than inside them because the two are replayed
/// as one block: the endpoint compares the pair, and a signature replayed without its text
/// is a different block than the one it minted.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CapturedSignature {
    scope: ProviderScope,
    shape: SignatureShape,
    reasoning: String,
    block: Block,
}

impl CapturedSignature {
    /// The durable record: `Block::OpaqueSignature` with this scope, this digest and the
    /// pinned policy.
    pub fn block(&self) -> &Block {
        &self.block
    }

    /// The provider and model that minted it. Only this pair may receive it back.
    pub fn scope(&self) -> &ProviderScope {
        &self.scope
    }

    /// How it was spelled, and therefore how it is handed back.
    pub fn shape(&self) -> &SignatureShape {
        &self.shape
    }

    /// The thinking text it signs, empty when the endpoint signed nothing the reader sees.
    pub fn reasoning(&self) -> &str {
        &self.reasoning
    }
}

/// One signature that may **not** be replayed, and why.
///
/// A refusal is a fact the caller can report; silently dropping the material would make
/// "the model continued without its old reasoning" look like the endpoint's doing.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WithheldSignature {
    recorded: ProviderScope,
    requested: ProviderScope,
    shape: &'static str,
    reason: String,
}

impl WithheldSignature {
    /// The sentence a report can carry: what was withheld, from whom to whom, and under
    /// which policy.
    pub fn reason(&self) -> &str {
        &self.reason
    }

    pub fn recorded_scope(&self) -> &ProviderScope {
        &self.recorded
    }

    pub fn requested_scope(&self) -> &ProviderScope {
        &self.requested
    }

    pub fn shape(&self) -> &'static str {
        self.shape
    }
}

/// What one request may carry, and what it may not.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ReplayPlan {
    /// Records minted by the scope this request is going to, in the order they arrived.
    pub replay: Vec<CapturedSignature>,
    /// Records that were in the store and are **not** travelling, each with its reason.
    pub withheld: Vec<WithheldSignature>,
}

impl ReplayPlan {
    pub fn is_empty(&self) -> bool {
        self.replay.is_empty()
    }
}

#[derive(Default)]
struct Inner {
    captured: Vec<CapturedSignature>,
    withheld: Vec<WithheldSignature>,
}

/// The signatures this endpoint has handed back, and the decision about replaying them.
///
/// Shared (`Arc`) rather than owned when two providers should be able to see the same
/// material: a turn that switches vendor mid-conversation is exactly the case the policy is
/// about, and two private stores would answer "nothing to replay" instead of "this may not
/// be replayed".
#[derive(Default)]
pub struct ReplayStore {
    inner: Mutex<Inner>,
}

impl fmt::Debug for ReplayStore {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let inner = self
            .inner
            .lock()
            .expect("the replay store is never held across awaits");
        // The signatures themselves are never printed: they are opaque vendor bytes, and a
        // log line is the last place they belong.
        formatter
            .debug_struct("ReplayStore")
            .field("captured", &inner.captured.len())
            .field("withheld", &inner.withheld.len())
            .finish()
    }
}

impl ReplayStore {
    pub fn new() -> ReplayStore {
        ReplayStore::default()
    }

    /// Records one signature the response actually carried, and returns its durable block.
    ///
    /// The digest is over the **bytes the endpoint sent**, so a reader holding the material
    /// can re-hash it and get the same number. The reference is content-addressed
    /// (`blob:sha256:…`): the block names the address a writer must land the material at.
    ///
    /// No event is written here — the log belongs to `pet-loop` — so what this layer owns is
    /// the *fact*: which bytes, which scope, which policy. A caller that commits this block
    /// is committing to land the same bytes under the same digest, which is checkable
    /// afterwards precisely because the address is the content hash.
    pub fn record(&self, scope: &ProviderScope, shape: SignatureShape, reasoning: &str) -> Block {
        let material = shape.material();
        let digest = sha256_digest(material.as_bytes());
        let block = Block::OpaqueSignature {
            opaque_ref: BlobRef::from_digest(&digest, material.len() as u64, None),
            opaque_digest: digest,
            portable: false,
            provider_scope: scope.clone(),
            replay_policy: REPLAY_POLICY_NEVER_ACROSS_PROVIDER.to_string(),
        };
        self.inner
            .lock()
            .expect("the replay store is never held across awaits")
            .captured
            .push(CapturedSignature {
                scope: scope.clone(),
                shape,
                reasoning: reasoning.to_string(),
                block: block.clone(),
            });
        block
    }

    /// Every record this store has produced, in arrival order.
    pub fn recorded(&self) -> Vec<Block> {
        self.inner
            .lock()
            .expect("the replay store is never held across awaits")
            .captured
            .iter()
            .map(|captured| captured.block.clone())
            .collect()
    }

    /// The captured signatures, material included, in arrival order.
    pub fn captured(&self) -> Vec<CapturedSignature> {
        self.inner
            .lock()
            .expect("the replay store is never held across awaits")
            .captured
            .clone()
    }

    /// Every signature this store has refused to replay, in the order the decisions were
    /// taken.
    pub fn withheld(&self) -> Vec<WithheldSignature> {
        self.inner
            .lock()
            .expect("the replay store is never held across awaits")
            .withheld
            .clone()
    }

    /// What a request going to `requested` may carry.
    ///
    /// The decision is one comparison, because the policy is one sentence: material minted
    /// for `(provider, model)` is replayed only to that same pair. Everything else is
    /// withheld *and recorded*, so the caller can say which record stayed behind instead of
    /// pretending the store was empty.
    pub fn plan(&self, requested: &ProviderScope) -> ReplayPlan {
        let mut inner = self
            .inner
            .lock()
            .expect("the replay store is never held across awaits");
        let mut plan = ReplayPlan::default();
        // Cloned out of the lock: the withholding bookkeeping below mutates the same
        // `Inner`, and a borrow of `captured` would hold it for the whole loop.
        let captured: Vec<CapturedSignature> = inner.captured.clone();
        for captured in captured {
            if captured.scope == *requested {
                plan.replay.push(captured.clone());
                continue;
            }
            let withheld = WithheldSignature {
                recorded: captured.scope.clone(),
                requested: requested.clone(),
                shape: captured.shape.label(),
                reason: format!(
                    "a {} minted by provider {:?} (model {:?}) was not replayed to provider \
                     {:?} (model {:?}): replayPolicy {REPLAY_POLICY_NEVER_ACROSS_PROVIDER}, \
                     because signature bytes are private to the endpoint that produced them \
                     and a second vendor cannot interpret them",
                    captured.shape.label(),
                    captured.scope.provider_id,
                    captured.scope.model_id,
                    requested.provider_id,
                    requested.model_id,
                ),
            };
            // One refusal per (record, request) pair: a request is planned once, and a
            // retry of the same request must not read as a second withheld signature.
            let already = inner.withheld.iter().any(|seen| {
                seen.recorded == withheld.recorded
                    && seen.requested == withheld.requested
                    && seen.shape == withheld.shape
            });
            if !already {
                inner.withheld.push(withheld.clone());
            }
            plan.withheld.push(withheld);
        }
        plan
    }

    /// Records a signature that was in scope but could not be placed, so "the material was
    /// there and the request could not express it" is a stated fact rather than a gap.
    pub fn withhold_placement(
        &self,
        scope: &ProviderScope,
        shape: &SignatureShape,
        reason: String,
    ) {
        let mut inner = self
            .inner
            .lock()
            .expect("the replay store is never held across awaits");
        let withheld = WithheldSignature {
            recorded: scope.clone(),
            requested: scope.clone(),
            shape: shape.label(),
            reason,
        };
        let already = inner
            .withheld
            .iter()
            .any(|seen| seen.reason == withheld.reason);
        if !already {
            inner.withheld.push(withheld);
        }
    }

    pub fn len(&self) -> usize {
        self.inner
            .lock()
            .expect("the replay store is never held across awaits")
            .captured
            .len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scope(provider: &str, model: &str) -> ProviderScope {
        ProviderScope {
            provider_id: provider.to_string(),
            model_id: model.to_string(),
        }
    }

    fn thinking(signature: &str) -> SignatureShape {
        SignatureShape::ThinkingSignature {
            signature: signature.to_string(),
        }
    }

    #[test]
    fn a_recorded_signature_names_its_scope_policy_and_exact_bytes() {
        let store = ReplayStore::new();
        let block = store.record(&scope("anthropic:m", "m"), thinking("sig-abc"), "why");
        match &block {
            Block::OpaqueSignature {
                opaque_digest,
                portable,
                provider_scope,
                replay_policy,
                opaque_ref,
            } => {
                assert!(!portable, "signature bytes are not portable");
                assert_eq!(provider_scope.provider_id, "anthropic:m");
                assert_eq!(provider_scope.model_id, "m");
                assert_eq!(replay_policy, REPLAY_POLICY_NEVER_ACROSS_PROVIDER);
                assert_eq!(opaque_digest, &sha256_digest(b"sig-abc"));
                assert_eq!(opaque_ref.digest, *opaque_digest);
                assert_eq!(opaque_ref.total_bytes, "sig-abc".len() as u64);
            }
            other => panic!("a signature must be an opaque block, got {other:?}"),
        }
    }

    #[test]
    fn the_same_scope_may_replay_and_another_scope_may_not() {
        let store = ReplayStore::new();
        let mine = scope("anthropic:m", "m");
        store.record(&mine, thinking("sig-abc"), "why");

        let same = store.plan(&mine);
        assert_eq!(same.replay.len(), 1);
        assert_eq!(same.replay[0].shape().material(), "sig-abc");
        assert!(same.withheld.is_empty());

        let other = store.plan(&scope("gemini:g", "g"));
        assert!(other.is_empty(), "another vendor may not receive the bytes");
        assert_eq!(other.withheld.len(), 1);
        let reason = other.withheld[0].reason();
        assert!(reason.contains("anthropic:m"), "got {reason:?}");
        assert!(reason.contains("gemini:g"), "got {reason:?}");
        assert!(
            reason.contains(REPLAY_POLICY_NEVER_ACROSS_PROVIDER),
            "the refusal names the policy it follows: {reason:?}"
        );
    }

    #[test]
    fn planning_the_same_refusal_twice_records_it_once() {
        let store = ReplayStore::new();
        store.record(&scope("anthropic:m", "m"), thinking("sig"), "why");
        store.plan(&scope("gemini:g", "g"));
        store.plan(&scope("gemini:g", "g"));
        assert_eq!(store.withheld().len(), 1);
    }

    #[test]
    fn an_empty_store_plans_nothing_and_invents_nothing() {
        let store = ReplayStore::new();
        assert!(store.is_empty());
        let plan = store.plan(&scope("anthropic:m", "m"));
        assert!(plan.replay.is_empty());
        assert!(plan.withheld.is_empty());
        assert!(store.recorded().is_empty());
    }

    #[test]
    fn a_placement_refusal_is_stated_rather_than_dropped() {
        let store = ReplayStore::new();
        let mine = scope("gemini:g", "g");
        let shape = SignatureShape::ThoughtSignature {
            signature: "sig".to_string(),
        };
        store.withhold_placement(
            &mine,
            &shape,
            "no functionCall part to carry it".to_string(),
        );
        let withheld = store.withheld();
        assert_eq!(withheld.len(), 1);
        assert_eq!(withheld[0].shape(), "thought_signature");
        assert!(withheld[0].reason().contains("no functionCall part"));
    }

    #[test]
    fn the_store_debug_prints_counts_and_never_the_bytes() {
        let store = ReplayStore::new();
        store.record(&scope("anthropic:m", "m"), thinking("very-secret"), "why");
        let text = format!("{store:?}");
        assert!(text.contains("captured: 1"), "got {text:?}");
        assert!(!text.contains("very-secret"), "got {text:?}");
    }
}
