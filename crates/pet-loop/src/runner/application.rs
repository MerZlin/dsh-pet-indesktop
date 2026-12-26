use std::collections::HashSet;
use std::ops::Range;
#[cfg(test)]
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex};

use pet_context::{HistorySource, ProjectedUserText, RowDecision};
use pet_kernel::event::EventEnvelope;
use pet_kernel::ports::{ChatMessage, ImagePart, ProviderRequest, Role, ToolMediaFact};
use pet_store::{ApplicationVerdict, Store, StoreError};
use serde_json::Value;

use super::TurnSession;
use crate::LoopError;

// A projection rebuilt after a tool, approval, or compaction must not restore a row
// rejected by the authority earlier in this turn.
pub(super) type Rejections = Arc<Mutex<HashSet<RejectedExcerpt>>>;

#[derive(PartialEq, Eq, Hash)]
pub(super) struct RejectedExcerpt {
    event: String,
    text: String,
    state: String,
    proof: String,
}

pub(super) struct StoreBlobs<'a>(pub &'a Store, pub Option<&'a TurnSession<'a>>);

impl pet_context::BlobReader for StoreBlobs<'_> {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.0.get_blob(digest).ok()
    }

    fn tool_media_image(&self, operation_id: &str, fact: &ToolMediaFact) -> Option<ImagePart> {
        let session = self.1?;
        if !session.tool_images_projection {
            return None;
        }
        let key = crate::attachments::tool_media_fact_key(operation_id, fact)?;
        let current_turn = session
            .read_media
            .iter()
            .any(|media| media.operation_id == operation_id);
        if current_turn
            && !session.sent_tool_media.contains(&key)
            && !session.admitted_tool_media.contains(&key)
        {
            return None;
        }
        if let Some(media) = session.read_media.iter().find(|media| {
            media.operation_id == operation_id
                && crate::attachments::read_media_key(media).as_deref() == Some(key.as_str())
        }) {
            return crate::attachments::media_part(&media.fact);
        }
        let wire_sha256 = fact.wire_sha256.as_deref()?;
        // A historical picture is replayable only when its own admission proof exists and
        // matches this operation, source and wire digest. The media blob's presence alone is
        // not evidence: a picture a window refused, or bytes left by another operation, must
        // not re-enter history on its own.
        let (proof_digest, proof_bytes) =
            crate::attachments::media_admission_proof_for_fact(operation_id, fact)?;
        let stored_proof = self.0.get_blob(&proof_digest).ok()?;
        if stored_proof != proof_bytes {
            return None;
        }
        let bytes = self.0.get_blob(wire_sha256).ok()?;
        if pet_kernel::canonical::sha256_digest(&bytes) != wire_sha256 {
            return None;
        }
        let wire_bytes = fact.wire_bytes.unwrap_or(fact.bytes);
        if bytes.len() as u64 != wire_bytes {
            return None;
        }
        Some(ImagePart {
            mime: fact.mime.clone(),
            sha256: wire_sha256.to_string(),
            source: fact.source.clone(),
            bytes: wire_bytes,
            data_base64: pet_kernel::base64::encode(&bytes),
        })
    }

    fn live_user_text(
        &self,
        event: &EventEnvelope,
        history: &mut dyn Iterator<Item = (&HistorySource, &ChatMessage)>,
    ) -> Option<ProjectedUserText> {
        let session = self.1?;
        if session.user_intent.as_ref()?.event_id != event.event_id {
            return None;
        }
        let history: Vec<_> = history.collect();
        Some(pet_context::project_live_user_text(
            &event.payload,
            &StoreBlobs(self.0, None),
            session.request.content.clone(),
            |block| {
                let reviewed = pet_context::review_c4_block(block, |rows| {
                    let mut decisions =
                        review_rows(&session.application_rejections, rows, |rows| {
                            self.0.c4_application_eligible(
                                &session.identity,
                                &session.snapshot.workspace_id,
                                session
                                    .runner
                                    .memory_persona
                                    .as_deref()
                                    .unwrap_or("assistant"),
                                rows,
                            )
                        });
                    drop_rows_already_in_history(rows, &mut decisions, || history.iter().copied());
                    decisions
                });
                reviewed
            },
        ))
    }
}

fn message_carries(row: &Value, source: &HistorySource, message: &ChatMessage) -> bool {
    if message.role != Role::User || row["key"].as_str() != Some(source.event_id.as_str()) {
        return false;
    }
    let Some(text) = message.text.get(source.request.clone()) else {
        return false;
    };
    let Some(excerpt) = row["text"].as_str() else {
        return false;
    };
    text == excerpt
        || excerpt
            .strip_suffix('…')
            .is_some_and(|head| text.len() > head.len() && text.starts_with(head))
}

/// Withholds rows whose source is already replayed as ordinary history in this request.
///
/// This is a display decision, never a verdict: the authority decided what may be sent, and
/// a row it allowed is dropped here only because the same source text is already in the
/// request. So the replacement is `Unavailable` — withheld from these bytes while the
/// candidate block keeps it for a later review — and never `Deny`, which this function
/// neither produces nor overwrites. A row the authority could not read keeps the state that
/// says so (and with it the candidate entry), and a refusal stays a refusal.
fn drop_rows_already_in_history<'a, I: Iterator<Item = (&'a HistorySource, &'a ChatMessage)>>(
    rows: &[Value],
    decisions: &mut [RowDecision],
    history: impl Fn() -> I,
) {
    for (row, decision) in rows.iter().zip(decisions) {
        if *decision != RowDecision::Allow {
            continue;
        }
        if history().any(|(source, message)| message_carries(row, source, message)) {
            *decision = RowDecision::Unavailable;
        }
    }
}

/// Turns the authority's answer into one verdict per row.
///
/// A `Result` here is the difference between "the authority said no" and "the authority
/// could not be asked"; the latter closes only the projection being built now. The
/// per-row distinction matters just as much: `Unavailable` withholds that row from these
/// bytes without remembering it as refused, so a temporary read failure can recover in
/// the same turn while a healthy peer keeps its place. Only `Deny` is a rejection this
/// turn remembers (I1).
fn review_rows(
    rejected: &Rejections,
    rows: &[Value],
    eligible: impl FnOnce(&[Value]) -> Result<Vec<ApplicationVerdict>, StoreError>,
) -> Vec<RowDecision> {
    let key = |row: &Value| {
        let field = |name| row[name].as_str().unwrap_or_default().to_owned();
        RejectedExcerpt {
            event: field("key"),
            text: field("text"),
            state: field("sourceState"),
            proof: field("sourceProof"),
        }
    };
    let Ok(verdicts) = eligible(rows) else {
        return Vec::new();
    };
    // A verdict vector that does not answer every row is not a set of denials: leave the
    // whole block unjudged so it is withheld and re-asked, never remembered as refused.
    if verdicts.len() != rows.len() {
        return Vec::new();
    }
    let mut verdicts = verdicts.into_iter();
    let Ok(mut rejected) = rejected.lock() else {
        return Vec::new();
    };
    rows.iter()
        .map(|row| {
            let key = key(row);
            match verdicts.next().expect("length checked") {
                ApplicationVerdict::Allow if !rejected.contains(&key) => RowDecision::Allow,
                // A row this turn already refused is not restored by a later Allow.
                ApplicationVerdict::Allow => RowDecision::Deny,
                ApplicationVerdict::Deny => {
                    rejected.insert(key);
                    RowDecision::Deny
                }
                // A row this turn already refused is not retried even if the authority now
                // says it merely cannot read it.
                ApplicationVerdict::Unavailable if rejected.contains(&key) => RowDecision::Deny,
                ApplicationVerdict::Unavailable => RowDecision::Unavailable,
            }
        })
        .collect()
}

/// The per-call re-read an adapter runs before each real POST.
///
/// Its answer is part of the interface, not a formality: `true` means this request now
/// carries a block re-read from the live authority for *this* attempt, which is what tells
/// the adapter to encode the body again and to refuse a transport replay it never asked
/// for. `false` means this attempt carries no live block — nothing was live to begin with,
/// or the re-read withdrew the last one — so the adapter keeps the body it already encoded
/// (or re-encodes it once on the attempt that stopped being live) and leaves the redirect
/// policy it always had in place.
pub(super) type Refresh = Box<dyn Fn(&mut ProviderRequest) -> bool + Send>;

tokio::task_local! {
    pub(super) static REFRESH: Option<Refresh>;
}

/// Runs this call's re-read, and answers whether the request now carries live material.
///
/// `false` has three causes and the adapter needs to tell none of them apart: no hook was
/// installed for this call (the request has no live application), the hook found nothing
/// live to put in it, or the hook withdrew the block the previous attempt carried. The
/// answer is about *bytes this projection kept*, never about text searched for a marker.
pub fn refresh_application_request(request: &mut ProviderRequest) -> bool {
    REFRESH
        .try_with(|refresh| {
            refresh
                .as_ref()
                .map(|refresh| refresh(request))
                .unwrap_or(false)
        })
        .unwrap_or(false)
}

fn live_slot_lost() -> LoopError {
    LoopError::Internal(
        "the assembled request no longer holds the live user message its application \
         projection was built from; the request was not sent rather than sent with an \
         unreviewed application block"
            .into(),
    )
}

/// The fitted message with only the application spans removed.
///
/// Same origin as the request itself: the context keeps the fitted bytes and the spans of
/// the block, so nothing is searched for in text that may have shifted (B1).
fn without_applications(
    original: &ChatMessage,
    ranges: &[Range<usize>],
    suffix: &str,
) -> Option<String> {
    let fitted = ProjectedUserText::from_mapped_text(original.text.clone(), ranges.to_vec())?;
    let mut text = fitted.reproject(|_| None).into_text();
    text.push_str(suffix);
    Some(text)
}

/// Reviews a mapped slot and says what the request must carry now.
///
/// The boolean is the first half. It is `true` only when the review put a block, or a row
/// prefix of one, back into an application span — the fact the adapter needs to re-encode
/// the body and to refuse a replay it never asked for. When the review withdraws a block the
/// answer is `false`, and the text is the same slot with that block gone.
///
/// `room` is the tokens this attempt may grow by, measured against `current`. The ledger is
/// in those same tokens and asks the estimator the window is charged with: a span is judged
/// on the text the slot would actually hold, because the estimator bills a wide character
/// more than its UTF-8 bytes and no byte count can stand in for that answer. A span is
/// restored only when the text with the decisions so far fits
/// `estimate_tokens(current) + room`; spans not yet reviewed are withheld in that probe, and
/// a withheld span only shrinks the result, so the slot this returns cannot leave the room.
/// A block is restored only as a whole row prefix that fits; the rest stays in the candidate
/// for the next POST (B2).
fn reviewed_text(
    mapped: &ProjectedUserText,
    current: &str,
    room: u64,
    mut review: impl FnMut(&str) -> Vec<String>,
) -> (String, bool) {
    // Ask the authority once per span. Every text below replays these answers, so a probe
    // never reaches the authority and never searches the slot for text that may have shifted.
    let mut answers: Vec<Vec<String>> = Vec::new();
    drop(mapped.reproject(|block| {
        answers.push(review(block));
        None
    }));

    let budget = pet_context::estimate_tokens(current).saturating_add(room);
    let mut chosen: Vec<Option<String>> = vec![None; answers.len()];
    let mut carried = false;
    for (span, candidates) in answers.iter().enumerate() {
        // Shortest first is the call site's order, so the longest prefix that fits the room
        // wins, and every row it does not take stays in the candidate for the next POST.
        for candidate in candidates
            .iter()
            .rev()
            .filter(|candidate| !candidate.is_empty())
        {
            chosen[span] = Some(candidate.clone());
            if pet_context::estimate_tokens(&project(mapped, &chosen)) <= budget {
                carried = true;
                break;
            }
            chosen[span] = None;
        }
    }
    (project(mapped, &chosen), carried)
}

/// `mapped` with each application span replaced by the choice recorded for it.
fn project(mapped: &ProjectedUserText, chosen: &[Option<String>]) -> String {
    let mut spans = chosen.iter();
    mapped
        .reproject(|_| spans.next().cloned().flatten())
        .into_text()
}

/// The assembled slot as the request must carry it.
struct LiveSlot {
    /// Exactly the bytes assembly put in this slot.
    assembled: String,
    /// The same bytes with only the application spans removed.
    plain: String,
    /// The same bytes with the spans still where the projection recorded them.
    mapped: ProjectedUserText,
    /// What assembly appended after the ask — an attachment it could not send, for one.
    /// The review may rewrite the ask's spans but never these bytes.
    suffix: String,
}

/// Resolves the live slot, or refuses this call before anything is encoded.
///
/// `Ok(None)` means the slot is this turn's ask but its spans no longer fit the message it
/// came with: the slot is rewritten from the fitted representation with only the
/// application spans removed, so this request carries no application bytes at all.
///
/// The identity checks are the point. A slot that is missing, carries another role, or no
/// longer starts with the fitted text is not "some other user message to rewrite" — the
/// message those ranges describe is gone, and guessing would edit text the authority never
/// reviewed (B1).
fn map_live_slot(
    index: usize,
    original: &ChatMessage,
    ranges: &[Range<usize>],
    messages: &mut [ChatMessage],
) -> Result<Option<LiveSlot>, LoopError> {
    if original.role != Role::User {
        return Err(live_slot_lost());
    }
    let message = messages.get_mut(index).ok_or_else(live_slot_lost)?;
    if message.role != Role::User {
        return Err(live_slot_lost());
    }
    let assembled = message.text.clone();
    let suffix = assembled
        .strip_prefix(&original.text)
        .ok_or_else(live_slot_lost)?
        .to_owned();
    let plain = without_applications(original, ranges, &suffix).ok_or_else(live_slot_lost)?;
    let Some(mapped) = ProjectedUserText::from_mapped_text(assembled.clone(), ranges.to_vec())
    else {
        message.text = plain.clone();
        return Ok(None);
    };
    Ok(Some(LiveSlot {
        assembled,
        plain,
        mapped,
        suffix,
    }))
}

/// The candidate re-projection, on the actual slot's own bytes.
///
/// The candidate was built from the ask before assembly appended anything, so its text is
/// not the slot's text; appending the slot's suffix to it is only safe when the two agree on
/// every byte outside their application spans. That comparison is the identity check: a
/// candidate that describes some other content is dropped (the visible projection is still
/// sent, suffix included) instead of overwriting the slot with text no one reviewed (B1).
fn candidate_slot(
    candidate: &pet_context::CandidateProjection,
    original: &ChatMessage,
    ranges: &[Range<usize>],
    slot: &LiveSlot,
) -> Option<ProjectedUserText> {
    let candidate_mapped = ProjectedUserText::from_mapped_text(
        candidate.text.clone(),
        candidate.applications.clone(),
    )?;
    let visible_plain =
        ProjectedUserText::from_mapped_text(original.text.clone(), ranges.to_vec())?
            .reproject(|_| None)
            .into_text();
    if candidate_mapped.reproject(|_| None).into_text() != visible_plain {
        return None;
    }
    ProjectedUserText::from_mapped_text(
        format!("{}{}", candidate.text, slot.suffix),
        candidate.applications.clone(),
    )
}

/// How much room this request's window leaves for the live slot.
#[derive(Clone, Copy, Debug)]
pub(super) struct ApplicationRoom {
    /// Tokens the whole prompt may occupy: the window minus the answer ceiling this
    /// request asks for, further capped below the prompt a previous attempt actually sent
    /// when this call is the bounded overflow recovery. A refresh that restores rows keeps
    /// `promptTokens + restored` inside this number, so the answer ceiling it was granted
    /// stays intact (or the recovery's "strictly smaller" rule does).
    pub prompt_room: u64,
    /// Tokens the assembled prompt is estimated at, the live slot included. This is the
    /// same number the answer ceiling and the usage row were computed from.
    pub prompt_tokens: u64,
}

/// One slot's per-attempt re-read, with the room its tokens may grow into.
struct SlotRefresh {
    index: usize,
    /// The request rebuilt with this slot's application spans removed.
    fallback: Vec<ChatMessage>,
    display_tokens: u64,
    /// The candidate (or the visible projection when no candidate differs) the review
    /// rewrites span by span.
    mapped: ProjectedUserText,
    room: ApplicationRoom,
    /// The bytes the previous attempt left in the slot, so a transport that hands the same
    /// request back cannot have it silently repaired into another message.
    expected: Arc<Mutex<String>>,
    /// The slot's token delta against `display`, mirrored for the closure tests. The
    /// production path stages the same delta on the attempt ledger; this only lets a test
    /// observe what the hook did.
    #[cfg(test)]
    restored: Arc<AtomicI64>,
}

impl SlotRefresh {
    fn apply(
        &self,
        request: &mut ProviderRequest,
        mut review: impl FnMut(&str, &[ChatMessage]) -> Vec<String>,
    ) -> bool {
        let holds_target = request.messages.get(self.index).is_some_and(|message| {
            message.role == Role::User
                && self
                    .expected
                    .lock()
                    .ok()
                    .is_some_and(|display| message.text == *display)
        });
        if !holds_target {
            let fallback_tokens = pet_context::estimate_tokens(&self.fallback[self.index].text);
            request.messages.clone_from(&self.fallback);
            self.stage_delta(fallback_tokens);
            return false;
        }
        let current = request.messages[self.index].text.clone();
        let current_tokens = pet_context::estimate_tokens(&current);
        // The assembled prompt less the slot's own tokens, plus what this attempt carries:
        // the room left is therefore about this attempt, not about the visible projection
        // the assembly measured (B2).
        let prompt_now = self
            .room
            .prompt_tokens
            .saturating_sub(self.display_tokens)
            .saturating_add(current_tokens);
        let remaining = self.room.prompt_room.saturating_sub(prompt_now);
        let (text, carried) = {
            let messages: &[ChatMessage] = &request.messages;
            reviewed_text(&self.mapped, &current, remaining, |block| {
                review(block, &messages[..self.index])
            })
        };
        if let Ok(mut display) = self.expected.lock() {
            *display = text.clone();
        }
        request.messages[self.index].text = text.clone();
        self.stage_delta(pet_context::estimate_tokens(&text));
        carried
    }

    fn stage_delta(&self, tokens: u64) {
        let delta = tokens as i64 - self.display_tokens as i64;
        pet_kernel::ports::AttemptLedger::stage_delta(delta);
        #[cfg(test)]
        self.restored.store(delta, Ordering::SeqCst);
    }
}

impl TurnSession<'_> {
    pub(super) fn application_refresh(
        &self,
        context: &pet_context::ContextState,
        messages: &mut [ChatMessage],
        room: ApplicationRoom,
    ) -> Result<Option<Refresh>, LoopError> {
        let Some((index, ranges, candidate)) = context.live_application() else {
            return Ok(None);
        };
        let original = context
            .stable_prefix
            .iter()
            .chain(&context.dynamic_tail)
            .nth(index)
            .ok_or_else(live_slot_lost)?;
        // Both branches go through the same check: the attempt's slot is this turn's ask,
        // and assembly's own bytes are its prefix. The candidate only changes the text
        // inside the application spans; it never gets to replace the slot outright (B1).
        let Some(slot) = map_live_slot(index, original, ranges, messages)? else {
            // The slot no longer carries the ranges it was mapped from; nothing live for a
            // later POST to re-read.
            return Ok(None);
        };
        let mapped = match candidate {
            Some(candidate) => match candidate_slot(candidate, original, ranges, &slot) {
                Some(mapped) => mapped,
                None => slot.mapped,
            },
            None => slot.mapped,
        };
        let display = slot.assembled;
        // If the request stops holding the message the mapping proved, it is rebuilt from
        // these bytes with only this block removed — never by writing into a slot that is
        // no longer that message, and never by rewriting every user message.
        let mut fallback = messages.to_vec();
        fallback[index].text = slot.plain;
        let display_tokens = pet_context::estimate_tokens(&display);
        let store = self.store().clone();
        let identity = self.identity.clone();
        let workspace = self.snapshot.workspace_id.clone();
        let persona = self
            .runner
            .memory_persona
            .as_deref()
            .unwrap_or("assistant")
            .to_owned();
        let rejected = self.application_rejections.clone();
        let slot = SlotRefresh {
            index,
            fallback,
            display_tokens,
            mapped,
            room,
            expected: Arc::new(Mutex::new(display)),
            #[cfg(test)]
            restored: Arc::default(),
        };
        let history_sources = context.history_sources().to_vec();
        Ok(Some(Box::new(move |request| {
            slot.apply(request, |block, history| {
                // The same display rule the assembly applied, now against the history this
                // attempt really carries, and the same authority review. What comes back is
                // the row prefixes the review would allow, shortest first.
                let mut decisions = Vec::new();
                pet_context::review_c4_block(block, |rows| {
                    let mut reviewed = review_rows(&rejected, rows, |rows| {
                        store.c4_application_eligible(&identity, &workspace, &persona, rows)
                    });
                    drop_rows_already_in_history(rows, &mut reviewed, || {
                        history_sources.iter().filter_map(|source| {
                            let message = history.get(source.index)?;
                            let assembled = slot.fallback.get(source.index)?;
                            (message.role == assembled.role && message.text == assembled.text)
                                .then_some((source, message))
                        })
                    });
                    decisions = reviewed.clone();
                    reviewed
                });
                pet_context::c4_visible_prefixes(block, &decisions)
            })
        })))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn row(key: &str, text: &str) -> Value {
        json!({"key": key, "text": text, "sourceState": "original", "sourceProof": "proof"})
    }

    #[test]
    fn a_slot_that_still_holds_the_fitted_text_maps_its_block() {
        let original = ChatMessage::new(Role::User, "ask BLOCK tail");
        let ranges: Vec<Range<usize>> = std::iter::once(4..9).collect();
        let mut messages = vec![
            ChatMessage::new(Role::User, "earlier user"),
            ChatMessage::new(Role::User, "ask BLOCK tail\n\nATTACHMENT"),
        ];
        let slot = map_live_slot(1, &original, &ranges, &mut messages)
            .expect("the slot is this turn's ask")
            .expect("the ranges fit");
        assert_eq!(slot.assembled, "ask BLOCK tail\n\nATTACHMENT");
        assert_eq!(slot.plain, "ask  tail\n\nATTACHMENT");
        assert_eq!(
            slot.mapped
                .reproject(|_| Some("REVIEWED".into()))
                .into_text(),
            "ask REVIEWED tail\n\nATTACHMENT"
        );
        assert_eq!(messages[0].text, "earlier user");
    }

    #[test]
    fn a_missing_or_shifted_slot_fails_locally_and_touches_no_message() {
        let original = ChatMessage::new(Role::User, "ask BLOCK tail");
        let ranges: Vec<Range<usize>> = std::iter::once(4..9).collect();
        // The slot is gone.
        let mut messages = vec![ChatMessage::new(Role::User, "ask BLOCK tail")];
        assert!(map_live_slot(1, &original, &ranges, &mut messages).is_err());
        assert_eq!(messages[0].text, "ask BLOCK tail");
        // The slot now holds another role.
        let mut messages = vec![ChatMessage::new(Role::Assistant, "ask BLOCK tail")];
        assert!(map_live_slot(0, &original, &ranges, &mut messages).is_err());
        assert_eq!(messages[0].text, "ask BLOCK tail");
        // Assembly put a notice before the fitted text: which bytes are the ask is now a
        // guess, so the turn fails here instead of rewriting any user message.
        let mut messages = vec![
            ChatMessage::new(Role::User, "another user message"),
            ChatMessage::new(Role::User, "notice\nask BLOCK tail"),
        ];
        assert!(map_live_slot(1, &original, &ranges, &mut messages).is_err());
        assert_eq!(messages[0].text, "another user message");
        assert_eq!(messages[1].text, "notice\nask BLOCK tail");
    }

    #[test]
    fn withdrawing_a_block_keeps_every_other_byte() {
        let original = ChatMessage::new(Role::User, "history\n\nBLOCK\n\nask");
        assert_eq!(
            without_applications(
                &original,
                &std::iter::once(9..14).collect::<Vec<_>>(),
                "\n\nATTACHMENT",
            )
            .as_deref(),
            Some("history\n\n\n\nask\n\nATTACHMENT")
        );
    }

    #[test]
    fn a_projection_that_withdrew_its_last_block_carries_nothing_live() {
        let mapped = ProjectedUserText::from_mapped_text(
            "ask BLOCK tail".to_string(),
            std::iter::once(4..9).collect(),
        )
        .expect("the span fits");
        let (text, carried) = reviewed_text(&mapped, "ask  tail", u64::MAX, |block| {
            vec![format!("REVIEWED {block}")]
        });
        assert!(carried, "a block the review kept is live material");
        assert_eq!(text, "ask REVIEWED BLOCK tail");

        // The authority withdrew the row: the review has no replacement for the span, so the
        // body loses the block and the attempt must not claim to carry one.
        let (text, carried) = reviewed_text(&mapped, "ask  tail", u64::MAX, |_| Vec::new());
        assert!(!carried, "a withdrawn block is not live material");
        assert_eq!(text, "ask  tail");
        // An empty replacement is dropped by `rewrite` without recording a span, so it is no
        // block either.
        let (text, carried) =
            reviewed_text(&mapped, "ask  tail", u64::MAX, |_| vec![String::new()]);
        assert!(!carried);
        assert_eq!(text, "ask  tail");
    }

    #[test]
    fn one_block_left_live_keeps_the_answer_true() {
        let mapped = ProjectedUserText::from_mapped_text(
            "ask BLOCK1 mid BLOCK2 tail".to_string(),
            vec![4..10, 15..21],
        )
        .expect("the spans fit");
        // One span withdrawn, one kept: the request still carries a re-read block.
        let (text, carried) = reviewed_text(&mapped, "ask  mid  tail", u64::MAX, |block| {
            if block != "BLOCK1" {
                vec!["KEPT".to_string()]
            } else {
                Default::default()
            }
        });
        assert!(carried);
        assert_eq!(text, "ask  mid KEPT tail");
        // Both withdrawn: the only answer that says "nothing live" is the one where no span
        // was refilled, and no block bytes remain.
        let (text, carried) = reviewed_text(&mapped, "ask  mid  tail", u64::MAX, |_| Vec::new());
        assert!(!carried);
        assert_eq!(text, "ask  mid  tail");
    }

    #[test]
    fn an_unavailable_authority_closes_one_projection_and_is_not_a_rejection() {
        let rows = [row("event:a", "A")];
        let rejected: Rejections = Default::default();
        assert!(review_rows(&rejected, &rows, |_| {
            Err(StoreError::StorageIo("the disk did not answer".into()))
        })
        .is_empty());
        assert!(
            rejected.lock().unwrap().is_empty(),
            "a failed read is not a verdict"
        );
        // The next projection reaches the authority and the same row is allowed.
        assert_eq!(
            review_rows(&rejected, &rows, |_| Ok(vec![ApplicationVerdict::Allow])),
            vec![RowDecision::Allow]
        );
        assert!(rejected.lock().unwrap().is_empty());
        // A definite denial is remembered, and it stays denied for this turn.
        assert_eq!(
            review_rows(&rejected, &rows, |_| Ok(vec![ApplicationVerdict::Deny])),
            vec![RowDecision::Deny]
        );
        assert_eq!(rejected.lock().unwrap().len(), 1);
        assert_eq!(
            review_rows(&rejected, &rows, |_| Ok(vec![ApplicationVerdict::Allow])),
            vec![RowDecision::Deny]
        );
    }

    #[test]
    fn an_unavailable_row_is_withheld_without_becoming_a_turn_rejection() {
        let rows = [row("event:a", "A"), row("event:b", "B")];
        let rejected: Rejections = Default::default();
        assert_eq!(
            review_rows(&rejected, &rows, |_| {
                Ok(vec![
                    ApplicationVerdict::Unavailable,
                    ApplicationVerdict::Allow,
                ])
            }),
            vec![RowDecision::Unavailable, RowDecision::Allow],
            "the unreadable row is withheld while its healthy peer still goes"
        );
        assert!(
            rejected.lock().unwrap().is_empty(),
            "a temporarily unreadable row is not a verdict"
        );
        // Recovery in the same turn: the next projection (or the next POST) sees the bytes.
        assert_eq!(
            review_rows(&rejected, &rows, |_| {
                Ok(vec![ApplicationVerdict::Allow, ApplicationVerdict::Allow])
            }),
            vec![RowDecision::Allow, RowDecision::Allow]
        );
        assert!(rejected.lock().unwrap().is_empty());
        // A denial is still remembered even after an unavailable answer for the same row.
        assert_eq!(
            review_rows(&rejected, &rows, |_| {
                Ok(vec![ApplicationVerdict::Deny, ApplicationVerdict::Allow])
            }),
            vec![RowDecision::Deny, RowDecision::Allow]
        );
        assert_eq!(rejected.lock().unwrap().len(), 1);
    }

    #[test]
    fn a_short_verdict_vector_is_not_a_denial() {
        let rows = [row("event:a", "A"), row("event:b", "B")];
        let rejected: Rejections = Default::default();
        assert!(
            review_rows(&rejected, &rows, |_| Ok(vec![ApplicationVerdict::Allow])).is_empty(),
            "an answer that does not cover every row withholds the whole block"
        );
        assert!(
            rejected.lock().unwrap().is_empty(),
            "a length mismatch is not a verdict"
        );
    }

    fn source(event_id: &str, request: Range<usize>) -> HistorySource {
        HistorySource {
            index: 0,
            event_id: event_id.into(),
            request,
        }
    }

    fn carries(excerpt: &str, message: &ChatMessage) -> bool {
        message_carries(
            &row("event:a", excerpt),
            &source("event:a", 0..message.text.len()),
            message,
        )
    }

    #[test]
    fn a_row_the_history_already_carries_is_withheld_and_not_denied() {
        let rows = [row("event:a", "SAME TEXT")];
        let rejected: Rejections = Default::default();
        let mut allowed = review_rows(&rejected, &rows, |_| Ok(vec![ApplicationVerdict::Allow]));
        let replayed = [ChatMessage::new(Role::User, "SAME TEXT")];
        let source = source("event:a", 0..9);
        drop_rows_already_in_history(&rows, &mut allowed, || {
            [(&source, &replayed[0])].into_iter()
        });
        assert_eq!(
            allowed,
            vec![RowDecision::Unavailable],
            "a duplicate is withheld from these bytes, not refused"
        );
        assert!(
            rejected.lock().unwrap().is_empty(),
            "a duplicate is not a verdict"
        );
        // The next projection asks again: the row's authority never changed.
        assert_eq!(
            review_rows(&rejected, &rows, |_| Ok(vec![ApplicationVerdict::Allow])),
            vec![RowDecision::Allow]
        );
    }

    #[test]
    fn a_cut_row_is_recognized_by_the_message_it_was_cut_from() {
        let text = "HEAD the authority kept…";
        let head = "HEAD the authority kept";
        let carried = [ChatMessage::new(
            Role::User,
            format!("{head} and the rest of the original"),
        )];
        assert!(carries(text, &carried[0]));

        // The same bytes at the head of a message are the source of this row regardless of
        // how long the original was, so the verdict does not depend on the 96-character cut.
        let long = ChatMessage::new(Role::User, format!("{head}{}", " more".repeat(100)));
        assert!(carries(text, &long));

        // Not the source: the message stops at the cut, starts before it, or is only
        // another message that happens to contain the head later on.
        for message in [
            ChatMessage::new(Role::User, head),
            ChatMessage::new(Role::User, format!("prefix {head} and the rest")),
            ChatMessage::new(Role::Assistant, format!("{head} and the rest")),
        ] {
            assert!(!carries(text, &message), "{}", message.text);
        }
    }

    #[test]
    fn a_host_shaped_history_turn_carries_the_request_it_was_cut_from() {
        let head = "HEAD the authority kept";
        let row_text = format!("{head}…");
        let original = format!("{head} and the rest of the original");
        let host = |tail: &str| {
            ChatMessage::new(
                Role::User,
                format!(
                    "{}ordinary background\n\n{}{tail}",
                    pet_context::HOST_BACKGROUND,
                    pet_context::HOST_REQUEST
                ),
            )
        };
        let mapped = |tail: &str| {
            let message = host(tail);
            let request = message.text.len() - tail.len()..message.text.len();
            (source("event:a", request), message)
        };
        let (host_source, host_message) = mapped(&original);
        assert!(
            message_carries(&row("event:a", &row_text), &host_source, &host_message),
            "a UI turn is replayed as background + request marker + the original"
        );
        let (short_source, short) = mapped("SHORT");
        assert!(message_carries(
            &row("event:a", "SHORT"),
            &short_source,
            &short
        ));
        // The marker alone is not evidence: the tail has to be the text this row was cut
        // from, and a message that merely ends with the original carries no marker at all.
        let (other_source, other) = mapped("another request");
        assert!(!message_carries(
            &row("event:a", &row_text),
            &other_source,
            &other
        ));
        let no_marker = ChatMessage::new(
            Role::User,
            format!(
                "{}ordinary background{original}",
                pet_context::HOST_BACKGROUND
            ),
        );
        assert!(!carries(&row_text, &no_marker));
    }

    #[test]
    fn a_row_that_was_not_cut_is_only_carried_by_the_whole_same_text() {
        let text = "SHORT";
        assert!(carries(text, &ChatMessage::new(Role::User, "SHORT")));
        for message in [
            ChatMessage::new(Role::User, "SHORT and more"),
            ChatMessage::new(Role::User, "a SHORT remark"),
            ChatMessage::new(Role::User, ""),
        ] {
            assert!(!carries(text, &message), "{}", message.text);
        }
    }

    #[test]
    fn deduplication_leaves_every_other_verdict_alone() {
        let rows = [
            row("event:a", "A"),
            row("event:b", "B"),
            row("event:c", "C"),
        ];
        let rejected: Rejections = Default::default();
        let mut decisions = review_rows(&rejected, &rows, |_| {
            Ok(vec![
                ApplicationVerdict::Unavailable,
                ApplicationVerdict::Deny,
                ApplicationVerdict::Allow,
            ])
        });
        let replayed = [
            ChatMessage::new(Role::User, "A"),
            ChatMessage::new(Role::User, "B"),
            ChatMessage::new(Role::User, "C"),
        ];
        let sources = [
            source("event:a", 0..1),
            source("event:b", 0..1),
            source("event:c", 0..1),
        ];
        drop_rows_already_in_history(&rows, &mut decisions, || sources.iter().zip(&replayed));
        assert_eq!(
            decisions,
            vec![
                RowDecision::Unavailable,
                RowDecision::Deny,
                RowDecision::Unavailable
            ],
            "an unreadable row keeps the state a later POST re-asks, a refusal stays one, \
             and only the allowed duplicate becomes withheld"
        );
        assert_eq!(
            rejected.lock().unwrap().len(),
            1,
            "no new refusal was written"
        );
    }

    #[test]
    fn different_events_with_a_shared_excerpt_keep_the_allowed_row() {
        let head = "模".repeat(96);
        let rows = [row("event:older", &format!("{head}…"))];
        let recent = [ChatMessage::new(Role::User, format!("{head}recent source"))];
        let mut decisions = [RowDecision::Allow];
        let recent_source = source("event:recent", 0..recent[0].text.len());
        drop_rows_already_in_history(&rows, &mut decisions, || {
            [(&recent_source, &recent[0])].into_iter()
        });
        assert_eq!(decisions, [RowDecision::Allow]);
    }

    #[test]
    fn a_row_is_withheld_only_while_history_carries_it() {
        let rows = [row("event:a", "TEXT")];
        let rejected: Rejections = Default::default();
        let mut decisions = review_rows(&rejected, &rows, |_| Ok(vec![ApplicationVerdict::Allow]));
        drop_rows_already_in_history(&rows, &mut decisions, std::iter::empty);
        assert_eq!(decisions, vec![RowDecision::Allow], "nothing to duplicate");
        // The same projection after the source left the history (a compaction or a shorter
        // window) carries the row again: the decision was about those bytes, not the row.
        let other = ChatMessage::new(Role::User, "SOME OTHER TEXT");
        let other_source = source("event:other", 0..other.text.len());
        drop_rows_already_in_history(&rows, &mut decisions, || {
            [(&other_source, &other)].into_iter()
        });
        assert_eq!(decisions, vec![RowDecision::Allow]);
    }

    const SUFFIX: &str = "\n\n[image not sent: the model's image input support is undeclared]";

    fn request(messages: Vec<ChatMessage>) -> ProviderRequest {
        ProviderRequest {
            request_id: "request:test".into(),
            provider_id: "test".into(),
            model_id: "test".into(),
            messages,
            tools: Vec::new(),
            max_tokens: 64,
            reasoning_enabled: false,
            attempts_remaining: 1,
            deadline_ms: None,
        }
    }

    fn refreshed(
        display: &str,
        mapped: ProjectedUserText,
        prompt_room: u64,
    ) -> (SlotRefresh, Arc<AtomicI64>) {
        let restored = Arc::new(AtomicI64::new(0));
        let display_tokens = pet_context::estimate_tokens(display);
        let slot = SlotRefresh {
            index: 0,
            fallback: vec![ChatMessage::new(Role::User, display)],
            display_tokens,
            mapped,
            room: ApplicationRoom {
                prompt_room: display_tokens.saturating_add(prompt_room),
                prompt_tokens: display_tokens,
            },
            expected: Arc::new(Mutex::new(display.to_owned())),
            restored: restored.clone(),
        };
        (slot, restored)
    }

    #[test]
    fn a_candidate_restores_rows_without_overwriting_the_slot_suffix() {
        let original = ChatMessage::new(Role::User, "ask  tail");
        let ranges: Vec<Range<usize>> = Vec::new();
        let mut messages = vec![ChatMessage::new(Role::User, format!("ask  tail{SUFFIX}"))];
        let slot = map_live_slot(0, &original, &ranges, &mut messages)
            .expect("the slot is the ask")
            .expect("no visible span still fits");
        assert_eq!(slot.suffix, SUFFIX, "the notice is what assembly appended");
        let candidate = pet_context::CandidateProjection {
            text: "ask BLOCK tail".into(),
            applications: std::iter::once(4..9).collect(),
        };
        let mapped = candidate_slot(&candidate, &original, &ranges, &slot)
            .expect("the candidate describes the same slot");
        assert_eq!(
            mapped.text(),
            format!("ask BLOCK tail{SUFFIX}"),
            "the candidate is re-projected on the slot's own suffix"
        );
        let (slot, restored) = refreshed(&messages[0].text, mapped, 100_000);
        let mut request = request(messages);
        // First POST: the authority cannot read the row, so the visible projection goes out
        // and the candidate keeps the row.
        assert!(!slot.apply(&mut request, |_, _| Vec::new()));
        assert_eq!(request.messages[0].text, format!("ask  tail{SUFFIX}"));
        assert_eq!(restored.load(Ordering::SeqCst), 0);
        // Retry of the same exchange: the row becomes readable. Only the span changes; the
        // attachment notice is not part of it and must survive.
        assert!(slot.apply(&mut request, |_, _| vec!["BLOCK".into()]));
        assert_eq!(request.messages[0].text, format!("ask BLOCK tail{SUFFIX}"));
        // A later POST sees the row refused: the span is withdrawn, the suffix stays.
        assert!(!slot.apply(&mut request, |_, _| Vec::new()));
        assert_eq!(request.messages[0].text, format!("ask  tail{SUFFIX}"));
        // A transport that hands back a different slot gets the fallback, which also keeps
        // the notice rather than trading it for an unrewritten message.
        request.messages[0].text = "rewritten by the transport".into();
        assert!(!slot.apply(&mut request, |_, _| vec!["BLOCK".into()]));
        assert_eq!(request.messages[0].text, format!("ask  tail{SUFFIX}"));
    }

    #[test]
    fn a_partially_withheld_candidate_keeps_each_row_and_the_suffix() {
        let original = ChatMessage::new(Role::User, "ask ONE  tail");
        let ranges: Vec<Range<usize>> = std::iter::once(4..7).collect();
        let mut messages = vec![ChatMessage::new(
            Role::User,
            format!("ask ONE  tail{SUFFIX}"),
        )];
        let slot = map_live_slot(0, &original, &ranges, &mut messages)
            .expect("the slot is the ask")
            .expect("the visible span fits");
        // ONE was visible; TWO was withheld by the display rule and stays in the candidate.
        let candidate = pet_context::CandidateProjection {
            text: "ask ONE TWO tail".into(),
            applications: vec![4..7, 8..11],
        };
        let mapped = candidate_slot(&candidate, &original, &ranges, &slot)
            .expect("both projections agree outside their spans");
        let (slot, _) = refreshed(&messages[0].text, mapped, 100_000);
        let mut request = request(messages);
        // Same exchange, first POST: the second block is still unavailable.
        assert!(slot.apply(&mut request, |block, _| {
            if block == "ONE" {
                vec!["ONE".into()]
            } else {
                Default::default()
            }
        }));
        assert_eq!(request.messages[0].text, format!("ask ONE  tail{SUFFIX}"));
        // Second POST: it recovers; the row the earlier attempt sent is not lost either.
        assert!(slot.apply(&mut request, |block, _| vec![block.into()]));
        assert_eq!(
            request.messages[0].text,
            format!("ask ONE TWO tail{SUFFIX}"),
            "the display and the candidate differ only inside their spans"
        );
    }

    #[test]
    fn a_candidate_that_describes_other_content_is_not_used() {
        let original = ChatMessage::new(Role::User, "ask  tail");
        let ranges: Vec<Range<usize>> = Vec::new();
        let mut messages = vec![ChatMessage::new(Role::User, format!("ask  tail{SUFFIX}"))];
        let slot = map_live_slot(0, &original, &ranges, &mut messages)
            .expect("the slot is the ask")
            .expect("no visible span still fits");
        let candidate = pet_context::CandidateProjection {
            text: "something else entirely".into(),
            applications: std::iter::once(0..9).collect(),
        };
        assert!(
            candidate_slot(&candidate, &original, &ranges, &slot).is_none(),
            "a candidate whose plain bytes differ is not a re-projection of this slot"
        );
    }

    #[test]
    fn a_restored_row_only_grows_the_prompt_by_the_room_it_was_given() {
        let original = ChatMessage::new(Role::User, "ask  tail");
        let ranges: Vec<Range<usize>> = Vec::new();
        let mut messages = vec![ChatMessage::new(Role::User, format!("ask  tail{SUFFIX}"))];
        let slot = map_live_slot(0, &original, &ranges, &mut messages)
            .expect("the slot is the ask")
            .expect("no visible span still fits");
        let candidate = pet_context::CandidateProjection {
            text: "ask ABCDEFGH tail".into(),
            applications: std::iter::once(4..12).collect(),
        };
        let mapped = candidate_slot(&candidate, &original, &ranges, &slot)
            .expect("the candidate describes the same slot");
        let display = messages[0].text.clone();
        let room = 1;
        let (slot, restored) = refreshed(&display, mapped, room);
        let mut request = request(messages);
        // Eight bytes move this slot's estimate by two tokens and five by one, so the whole
        // row does not fit one token of room while its five-byte prefix does.
        assert!(slot.apply(&mut request, |block, _| {
            vec![
                block[..1].to_string(),
                block[..5].to_string(),
                block.to_string(),
            ]
        }));
        assert_eq!(request.messages[0].text, format!("ask ABCDE tail{SUFFIX}"));
        let delta = restored.load(Ordering::SeqCst);
        assert_eq!(
            delta, 1,
            "the booked delta is the estimate's own difference"
        );
        assert!(
            pet_context::estimate_tokens(&request.messages[0].text)
                <= pet_context::estimate_tokens(&display) + room,
            "the booked prompt includes what the review actually added"
        );
    }

    #[test]
    fn a_cjk_row_that_fits_the_byte_ledger_is_withheld_by_the_estimator() {
        // One CJK character is three UTF-8 bytes, inside the four bytes a one-token room used
        // to buy, but the estimator charges it five: two tokens, not three quarters of one.
        let current = "ask tail";
        let mapped = ProjectedUserText::from_mapped_text(
            "ask 中tail".into(),
            std::iter::once(4..7).collect(),
        )
        .expect("the span fits");
        assert_eq!(
            mapped.text().len() - current.len(),
            3,
            "the old ledger's premise: three bytes fit one token's worth of bytes"
        );
        assert!(
            pet_context::estimate_tokens(mapped.text()) > pet_context::estimate_tokens(current) + 1,
            "the same row costs two tokens"
        );
        let (text, carried) = reviewed_text(&mapped, current, 1, |block| vec![block.to_owned()]);
        assert!(!carried, "two tokens do not fit one token of room");
        assert_eq!(text, current);
        // The same row is live once the room really is two tokens: the answer follows the
        // estimate, so the byte count decides nothing.
        let (text, carried) = reviewed_text(&mapped, current, 2, |block| vec![block.to_owned()]);
        assert!(carried);
        assert_eq!(text, mapped.text());
    }

    #[test]
    fn a_mixed_row_that_fits_the_byte_ledger_is_withheld_by_the_estimator() {
        // Four UTF-8 bytes, exactly one token of room under a byte ledger, but one of them is
        // wide, so the estimator bills six: two tokens.
        let current = "ask tail";
        let mapped = ProjectedUserText::from_mapped_text(
            "ask 中atail".into(),
            std::iter::once(4..8).collect(),
        )
        .expect("the span fits");
        assert_eq!(
            mapped.text().len() - current.len(),
            pet_context::BYTES_PER_TOKEN as usize
        );
        assert!(
            pet_context::estimate_tokens(mapped.text()) > pet_context::estimate_tokens(current) + 1
        );
        let (text, carried) = reviewed_text(&mapped, current, 1, |block| vec![block.to_owned()]);
        assert!(
            !carried,
            "a four-byte row is not a one-token row when one byte is wide"
        );
        assert_eq!(text, current);
    }

    #[test]
    fn every_character_composition_stays_inside_the_room_it_was_given() {
        // The ledger promises a token bound, and the rate a character is billed at depends on
        // its class rather than on its byte length: the bound has to hold for ASCII, CJK and
        // the two mixed, at every room a retry can be handed.
        for (head, block, tail) in [
            ("ask ", "ABCDE", " tail"),
            ("ask ", "中", " tail"),
            ("ask ", "中a", " tail"),
            ("问 ", "abc", " 好"),
            ("问 ", "中文", " 好"),
        ] {
            for room in 0..4 {
                let current = format!("{head}{tail}");
                let mapped = ProjectedUserText::from_mapped_text(
                    format!("{head}{block}{tail}"),
                    std::iter::once(head.len()..head.len() + block.len()).collect(),
                )
                .expect("the span fits");
                let (text, _) =
                    reviewed_text(&mapped, &current, room, |text| vec![text.to_owned()]);
                assert!(
                    pet_context::estimate_tokens(&text)
                        <= pet_context::estimate_tokens(&current) + room,
                    "{current:?} with {block:?} at room {room} estimated {} over {}",
                    pet_context::estimate_tokens(&text),
                    pet_context::estimate_tokens(&current) + room
                );
            }
        }
    }

    #[test]
    fn a_recovered_row_is_withheld_when_the_window_has_no_room_for_it() {
        let original = ChatMessage::new(Role::User, "ask  tail");
        let ranges: Vec<Range<usize>> = Vec::new();
        let mut messages = vec![ChatMessage::new(Role::User, format!("ask  tail{SUFFIX}"))];
        let slot = map_live_slot(0, &original, &ranges, &mut messages)
            .expect("the slot is the ask")
            .expect("no visible span still fits");
        let candidate = pet_context::CandidateProjection {
            text: "ask BLOCK tail".into(),
            applications: std::iter::once(4..9).collect(),
        };
        let mapped = candidate_slot(&candidate, &original, &ranges, &slot)
            .expect("the candidate describes the same slot");
        let display = messages[0].text.clone();
        // No prompt room at all: the row is readable, but this attempt may not grow.
        let (slot, restored) = refreshed(&display, mapped, 0);
        let mut request = request(messages);
        assert!(!slot.apply(&mut request, |_, _| vec!["BLOCK".into()]));
        assert_eq!(request.messages[0].text, display);
        assert_eq!(
            restored.load(Ordering::SeqCst),
            0,
            "nothing was added or booked"
        );
    }
}
