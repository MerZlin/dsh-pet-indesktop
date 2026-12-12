//! Branch switches, and the one reader that turns a fork chain back into history.
//!
//! Taking a message back is not an edit of the log: it is a new `branch` record
//! appended to the parent's log, and a reader that answers "what is this branch's
//! conversation" out of the fork chain. Nothing is deleted, the parent stays readable,
//! and every consumer that needs history reads it through [`Store::canonical_history`]
//! instead of assembling a second version of the past.
//!
//! Four facts this module exists to keep apart:
//!
//! * **A fork is a record in the parent, not a field on the child.** It is written
//!   after the cut (`record_branch_fork` never places it below `forkedAtSequence`), so
//!   the child's inherited history is "the parent's records through the cut" and the
//!   fork record itself is never part of what the child inherits.
//! * **The anchor is stated, not inferred.** `anchorEventId`/`anchorSequence` name the
//!   user record the cut sits in front of, and every read re-checks that the record is
//!   really there, really a user message, and really the turn the record blames. A cut
//!   that cannot be re-established is an error, never a plausible-looking guess.
//! * **Sequences are branch-local, positions are lineage-wide.** `sequence` is
//!   monotonic *within* `(session, branch)` and a child branch starts at 1 again, so a
//!   merged history cannot carry the raw numbers: two live records would both be "3".
//!   The projection therefore exposes each record at
//!   `lineage offset of its branch + its own sequence`, which is a stable function of
//!   the fork chain alone — the same record has the same position before and after a
//!   restart, and a compaction's recorded `eventRange` (written in that same space by
//!   the assembly that chose it) needs no translation.
//! * **A late record belongs to the branch it was written in.** A cancelled turn's
//!   terminal, a straggling tool result, or a retry that lost the race all land on the
//!   old branch after the cut; the cut is what keeps them out of the new branch, which
//!   is why this reader has no "ignore late events" special case to get wrong.

use std::collections::BTreeSet;

use serde_json::json;

use pet_kernel::event::{
    validate_event, BranchForkPayload, BranchReason, Category, EventEnvelope, ForkActor,
};
use pet_kernel::ids::Identity;

use crate::error::{classify_sqlite, StoreError};
use crate::recovery::decode_envelope;
use crate::{NewEvent, Store};

/// How many forks one lineage may chain through.
///
/// A cap, not a policy: a lineage deeper than this is either a corrupted chain or a
/// cycle the walk must not spin on. 64 is far past any conversation a person has
/// (each hop is one taken-back message) and small enough to bound the read cost.
pub const MAX_LINEAGE_DEPTH: usize = 64;

/// A branch switch, as the log states it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BranchFork {
    /// The branch this record creates.
    pub branch_id: String,
    pub parent_branch_id: String,
    /// The last parent record the child inherits.
    pub forked_at_sequence: u64,
    /// The user record the cut sits in front of (`forked_at_sequence + 1`).
    pub anchor_event_id: String,
    pub anchor_sequence: u64,
    pub from_turn_id: String,
    pub reason: String,
    pub actor: String,
    /// The record that states all of the above.
    pub declaration_event_id: String,
    pub declaration_sequence: u64,
    /// Its creation time — the envelope's `recordedAt`, which is the only clock a
    /// durable record has.
    pub declared_at: String,
}

/// One branch switch, as a caller asks for it.
#[derive(Clone, Debug)]
pub struct BranchForkRequest {
    /// The id of the record that will be written. Required rather than generated: a
    /// caller that retries must be able to say "this is the same record", and the
    /// store's own idempotency then has something to compare.
    pub event_id: String,
    /// The **parent** branch's identity: where the record is written. A fork is stated
    /// by the branch being left, so its `branch_id` is the parent's.
    pub identity: Identity,
    /// The branch being created.
    pub branch_id: String,
    /// The turn the fork leaves behind (the message being taken back).
    pub from_turn_id: String,
    /// The user record the cut sits in front of.
    pub anchor_event_id: String,
    pub reason: BranchReason,
    pub actor: ForkActor,
    /// Creation time; `None` takes the clock at write time.
    pub recorded_at: Option<String>,
}

impl BranchForkRequest {
    /// A person taking one message back.
    pub fn recall(
        identity: &Identity,
        event_id: impl Into<String>,
        branch_id: impl Into<String>,
        from_turn_id: impl Into<String>,
        anchor_event_id: impl Into<String>,
    ) -> BranchForkRequest {
        BranchForkRequest {
            event_id: event_id.into(),
            identity: identity.clone(),
            branch_id: branch_id.into(),
            from_turn_id: from_turn_id.into(),
            anchor_event_id: anchor_event_id.into(),
            reason: BranchReason::Undo,
            actor: ForkActor::User,
            recorded_at: None,
        }
    }
}

/// One branch's slice of a lineage, with the cut that ends it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LineageSegment {
    pub branch_id: String,
    /// The last record of this branch the lineage takes; `None` for the leaf (which
    /// contributes everything it has).
    pub inherited_through: Option<u64>,
    /// The oldest record of this branch the store still has (`retention` moves it).
    pub retained_from: u64,
    /// The newest record this segment contributes.
    pub last_sequence: u64,
    /// The lineage position of `retained_from`.
    pub first_position: u64,
    /// How many records this segment contributes.
    pub records: u64,
}

impl LineageSegment {
    /// The lineage position of one of this branch's own sequences.
    ///
    /// `None` when the record is outside what this segment contributes — above the cut,
    /// below the retained floor, or in a segment that contributes nothing at all (a cut
    /// at 0, or a branch that has not written yet). A position is never invented for a
    /// record the lineage does not hold.
    pub fn position_of(&self, sequence: u64) -> Option<u64> {
        if self.records == 0 || sequence < self.retained_from || sequence > self.last_sequence {
            return None;
        }
        Some(self.first_position + (sequence - self.retained_from))
    }

    /// The last lineage position this segment contributes (`first_position - 1` when it
    /// contributes nothing).
    pub fn last_position(&self) -> u64 {
        self.first_position + self.records - 1
    }
}

/// The history one branch really has: its ancestors' records through each cut, then its
/// own.
///
/// `events` is ascending by lineage position. The records are the stored ones; the only
/// thing this view changes is `sequence`, which is stated at its lineage position so a
/// single flat log can express a fork chain (see the module docs).
#[derive(Clone, Debug, PartialEq)]
pub struct CanonicalHistory {
    pub branch_id: String,
    pub events: Vec<EventEnvelope>,
    /// Root first, leaf last. Empty for a branch nobody forked.
    pub segments: Vec<LineageSegment>,
    /// Root first, leaf last: one entry per fork this lineage walks through.
    pub forks: Vec<BranchFork>,
    /// True when records exist before `events[0]` and were not returned.
    pub truncated_before: bool,
    /// The newest `context_compaction` record below the window, as the fact it states.
    ///
    /// A summary that fell out of the window is still what the prompt rests on; without
    /// this the assembly would read already-folded history as history it lost.
    pub earlier_compaction: Option<EventEnvelope>,
}

impl CanonicalHistory {
    /// The lineage position of the first record returned (`0` for an empty history).
    pub fn first_position(&self) -> u64 {
        self.events.first().map(|event| event.sequence).unwrap_or(0)
    }

    /// The segment a **lineage position** falls in.
    pub fn segment_of_position(&self, position: u64) -> Option<&LineageSegment> {
        self.segments.iter().find(|segment| {
            segment.records > 0
                && position >= segment.first_position
                && position <= segment.last_position()
        })
    }
}

pub(crate) fn verify_visible_fork_anchor(
    connection: &rusqlite::Connection,
    event: &NewEvent,
) -> Result<(), StoreError> {
    let identity = &event.identity;
    if Store::history_head(connection, identity)?.as_deref() != Some(identity.branch_id.as_str()) {
        return Err(StoreError::BranchUnrecoverable {
            branch_id: event.payload["branchId"]
                .as_str()
                .unwrap_or_default()
                .into(),
            reason: "competing_head",
            detail: "the parent is no longer the active history head".into(),
        });
    }
    let unsettled: bool = connection.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE session_id=?1 AND branch_id=?2 AND published_at IS NULL)",
        rusqlite::params![identity.session_id, identity.branch_id], |row| row.get(0),
    ).map_err(|error| classify_sqlite(&error))?;
    if unsettled {
        return Err(StoreError::IllegalState(
            "parent acquired unpublished events before branch commit".into(),
        ));
    }
    let visible: bool = connection
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM visible_history_events WHERE event_id=?1
         AND session_id=?2 AND branch_id=?3 AND category='user_intent'
         AND json_extract(envelope,'$.identity.profileId')=?4
         AND json_extract(envelope,'$.identity.backendId')=?5)",
            rusqlite::params![
                event.payload["anchorEventId"].as_str(),
                identity.session_id,
                identity.branch_id,
                identity.profile_id,
                identity.backend_id
            ],
            |row| row.get(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    if visible {
        Ok(())
    } else {
        Err(StoreError::BranchUnrecoverable {
            branch_id: event.payload["branchId"]
                .as_str()
                .unwrap_or_default()
                .into(),
            reason: "anchor_not_visible",
            detail: "the anchor is no longer visible at branch commit".into(),
        })
    }
}

pub(crate) fn recall_declaration_row(
    connection: &rusqlite::Connection,
    identity: &Identity,
) -> Result<Option<u64>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT row_id, envelope, row_digest, published_at, branch_id FROM events
         WHERE session_id=?1 AND category='branch' AND published_at IS NOT NULL
         AND json_extract(envelope,'$.payload.branchId')=?2 LIMIT 2",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let mut current = identity.clone();
    let mut seen = BTreeSet::new();
    let mut declaration = None;
    while seen.len() <= MAX_LINEAGE_DEPTH && seen.insert(current.branch_id.clone()) {
        let mut rows = statement
            .query(rusqlite::params![current.session_id, current.branch_id])
            .map_err(|error| classify_sqlite(&error))?;
        let Some(row) = rows.next().map_err(|error| classify_sqlite(&error))? else {
            if declaration.is_some() {
                Store::replacement_head(connection, &current)?;
            }
            return Ok(declaration);
        };
        let row_id: u64 = row.get(0).map_err(|error| classify_sqlite(&error))?;
        let text: String = row.get(1).map_err(|error| classify_sqlite(&error))?;
        let digest: String = row.get(2).map_err(|error| classify_sqlite(&error))?;
        let published: String = row.get(3).map_err(|error| classify_sqlite(&error))?;
        let parent: String = row.get(4).map_err(|error| classify_sqlite(&error))?;
        let event = decode_envelope(&text, &digest, Some(&published))?;
        let fork = fork_from_record(&event)?;
        if rows
            .next()
            .map_err(|error| classify_sqlite(&error))?
            .is_some()
            || event.identity.session_id != current.session_id
            || event.identity.profile_id != current.profile_id
            || event.identity.backend_id != current.backend_id
            || event.identity.branch_id != parent
            || fork.parent_branch_id != parent
            || !matches!(fork.reason.as_str(), "undo" | "retry")
            || declaration.is_some_and(|child_row| row_id >= child_row)
        {
            return Err(StoreError::IllegalState(
                "ambiguous fork declaration for history coordinate".into(),
            ));
        }
        let anchor_exists: bool = connection.query_row(
            "SELECT EXISTS(SELECT 1 FROM events WHERE event_id=?1 AND session_id=?2 AND branch_id=?3
             AND sequence=?4 AND row_id<?5 AND category='user_intent' AND published_at IS NOT NULL
             AND json_extract(envelope,'$.identity.profileId')=?6
             AND json_extract(envelope,'$.identity.backendId')=?7
             AND (turn_id IS NULL OR turn_id=?8))",
            rusqlite::params![fork.anchor_event_id, current.session_id, parent, fork.anchor_sequence,
                row_id, current.profile_id, current.backend_id, fork.from_turn_id],
            |anchor| anchor.get(0),
        ).map_err(|error| classify_sqlite(&error))?;
        let floor = crate::retention::read_floor(connection, &current.session_id, &parent)?;
        if !anchor_exists || (floor != 0 && floor >= fork.forked_at_sequence) {
            return Err(StoreError::IllegalState(
                "fork anchor was pruned or cannot be read".into(),
            ));
        }
        declaration.get_or_insert(row_id);
        current.branch_id = parent;
    }
    Err(StoreError::IllegalState(
        "fork lineage is cyclic or exceeds lineage limit".into(),
    ))
}

impl Store {
    pub fn current_history_head(&self, identity: &Identity) -> Result<Option<String>, StoreError> {
        let mut reader = self.reader()?;
        let snapshot = reader
            .transaction()
            .map_err(|error| classify_sqlite(&error))?;
        Self::history_head(&snapshot, identity)
    }

    pub(crate) fn history_head(
        connection: &rusqlite::Connection,
        identity: &Identity,
    ) -> Result<Option<String>, StoreError> {
        if crate::history_memory::boundary(
            connection,
            &identity.profile_id,
            &identity.backend_id,
            &identity.session_id,
        )?
        .1
        {
            return Ok(None);
        }
        Self::replacement_head(connection, identity).map(Some)
    }

    fn replacement_head(
        connection: &rusqlite::Connection,
        identity: &Identity,
    ) -> Result<String, StoreError> {
        let mut statement = connection
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events
             WHERE session_id=?1 AND branch_id=?2 AND category='branch' AND published_at IS NOT NULL
             AND json_extract(envelope,'$.identity.profileId')=?3
             AND json_extract(envelope,'$.identity.backendId')=?4
             AND json_extract(envelope,'$.payload.reason') IN ('undo','retry')
             ORDER BY sequence DESC LIMIT 2",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let mut current = identity.branch_id.clone();
        for _ in 0..=MAX_LINEAGE_DEPTH {
            let mut rows = statement
                .query(rusqlite::params![
                    identity.session_id,
                    current,
                    identity.profile_id,
                    identity.backend_id
                ])
                .map_err(|error| classify_sqlite(&error))?;
            let Some(row) = rows.next().map_err(|error| classify_sqlite(&error))? else {
                return Ok(current);
            };
            let text: String = row.get(0).map_err(|error| classify_sqlite(&error))?;
            let digest: String = row.get(1).map_err(|error| classify_sqlite(&error))?;
            let published: String = row.get(2).map_err(|error| classify_sqlite(&error))?;
            let fork = fork_from_record(&decode_envelope(&text, &digest, Some(&published))?)?;
            if rows
                .next()
                .map_err(|error| classify_sqlite(&error))?
                .is_some()
            {
                return Err(StoreError::IllegalState(
                    "ambiguous replacement history head".into(),
                ));
            }
            current = fork.branch_id;
        }
        Err(StoreError::IllegalState(
            "replacement history head exceeds lineage limit".into(),
        ))
    }

    /// Appends one branch switch to the parent's log.
    ///
    /// Everything the record states is checked against the log before it is written, so
    /// a fork that could not be read back is refused here rather than becoming a branch
    /// nobody can reconstruct:
    ///
    /// * the anchor record exists, is published, lives in the parent branch and is a
    ///   `user_intent` (a cut in front of a model answer or a tool call is not "the
    ///   user's message was taken back");
    /// * its own sequence is exactly `forked_at_sequence + 1`;
    /// * its turn is the `from_turn_id` the record blames;
    /// * the derived cut is at or above the parent's retained floor (a pruned anchor
    ///   cannot be re-established) and at or inside what the parent has published;
    /// * the branch is not its own parent, and no other branch was forked from the same
    ///   (parent, cut): two competing heads from one point is not a chain (U7).
    ///
    /// A repeated request is answered with the existing record — one click repeated is
    /// still one fork — and the same branch forked at a *different* cut is refused
    /// instead of silently creating a second history.
    pub fn record_branch_fork(&self, request: BranchForkRequest) -> Result<BranchFork, StoreError> {
        let parent = request.identity.branch_id.clone();
        let session = request.identity.session_id.clone();
        if request.branch_id == parent {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "self_parent",
                detail: format!("a branch that is its own parent ({parent}) is not a fork (U4)"),
            });
        }
        if let Some(existing) = self.branch_fork(&session, &request.branch_id)? {
            // The same fork asked for twice: one record, one branch.
            if existing.parent_branch_id == parent
                && existing.anchor_event_id == request.anchor_event_id
                && existing.from_turn_id == request.from_turn_id
            {
                return Ok(existing);
            }
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "fork_declaration_conflict",
                detail: format!(
                    "branch {} was already forked from {} at anchor {}; refusing a second, \
                     different declaration for the same branch",
                    request.branch_id, existing.parent_branch_id, existing.anchor_event_id
                ),
            });
        }

        let anchor = self.event_by_id(&request.anchor_event_id)?.ok_or_else(|| {
            StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "anchor_missing",
                detail: format!(
                    "no record {} in this store, so the cut this fork claims cannot be \
                     re-established",
                    request.anchor_event_id
                ),
            }
        })?;
        if anchor.watermark.published_at.is_none() {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "anchor_unpublished",
                detail: format!(
                    "record {} is not published yet, so it is not history a new branch may \
                     inherit",
                    request.anchor_event_id
                ),
            });
        }
        if anchor.identity.session_id != session || anchor.identity.branch_id != parent {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "anchor_foreign",
                detail: format!(
                    "record {} belongs to {} ({}), not to the branch being left ({parent})",
                    request.anchor_event_id, anchor.identity.branch_id, anchor.identity.session_id
                ),
            });
        }
        if anchor.category != Category::UserIntent {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "anchor_not_a_user_message",
                detail: format!(
                    "record {} is a {}, not a user message: a cut in front of it does not \
                     mean the user's message was taken back",
                    request.anchor_event_id,
                    crate::recovery::category_name(anchor.category)
                ),
            });
        }
        if anchor.sequence < 2 {
            // A cut at 0 is legal in exactly one case: the branch being left is itself a
            // fork, so there *is* history in front of its first own record — the prefix it
            // inherited. Without that, "before this message" is nothing at all, and the
            // contract refuses to invent an anchor for it (U4).
            if self.branch_fork(&session, &parent)?.is_none() {
                return Err(StoreError::BranchUnrecoverable {
                    branch_id: request.branch_id.clone(),
                    reason: "anchor_absent",
                    detail: format!(
                        "record {} is the first event of {parent}, which is not itself a fork: \
                         there is nothing before it to fork at (U4)",
                        request.anchor_event_id
                    ),
                });
            }
        }
        let anchor_turn = anchor.identity.turn_id.clone().unwrap_or_default();
        if !anchor_turn.is_empty() && anchor_turn != request.from_turn_id {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "anchor_turn_mismatch",
                detail: format!(
                    "record {} belongs to turn {anchor_turn}, but this fork blames {}",
                    request.anchor_event_id, request.from_turn_id
                ),
            });
        }
        let cut = anchor.sequence - 1;

        let floor = self.retention_floor(&session, &parent)?;
        if cut >= 1 && cut < floor {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "cut_below_retention_floor",
                detail: format!(
                    "the parent's records were pruned through {floor}, so a cut at {cut} \
                     cannot be rebuilt from what is left"
                ),
            });
        }
        let (published_through, unsettled) = self.parent_watermarks(&session, &parent)?;
        if cut > published_through {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "cut_above_parent",
                detail: format!(
                    "the cut at {cut} is past the parent's last published record \
                     ({published_through})"
                ),
            });
        }
        if unsettled > 0 {
            // Publishing the fork would publish the parent's in-flight records with it:
            // a side effect the fork has no business having (the recall path settles the
            // turn first, and a turn that is still writing is not a turn that was taken
            // back).
            return Err(StoreError::IllegalState(format!(
                "branch {parent} has {unsettled} durable record(s) not published yet; \
                 settle the turn before forking, so the switch does not publish them"
            )));
        }
        if let Some(competing) = self.competing_head(&session, &parent, cut, &request.branch_id)? {
            return Err(StoreError::BranchUnrecoverable {
                branch_id: request.branch_id.clone(),
                reason: "competing_head",
                detail: format!(
                    "branch {competing} was already forked from {parent} at the same cut \
                     ({cut}); one cut has one new head (U7)"
                ),
            });
        }

        let payload = json!({
            "branchId": request.branch_id,
            "parentBranchId": parent,
            "forkedAtSequence": cut,
            "reason": request.reason.as_str(),
            "fromTurnId": request.from_turn_id,
            "anchorEventId": request.anchor_event_id,
            "anchorSequence": anchor.sequence,
            "actor": request.actor.as_str(),
        });
        let mut new_event = NewEvent::new(
            request.event_id,
            Category::Branch,
            &request.identity,
            payload,
        );
        if let Some(recorded_at) = request.recorded_at {
            new_event.recorded_at = recorded_at;
        }
        let written = self.append_branch_declaration(new_event)?;
        let declaration = written
            .first()
            .ok_or_else(|| {
                StoreError::IllegalState("append_events wrote no branch record".to_string())
            })?
            .clone();
        fork_from_record(&declaration)
    }

    /// The fork that created `branch_id`, if it was created by one.
    ///
    /// `Ok(None)` means "nobody forked this branch", which is a fact about the branch
    /// and not a failure to read: the branch is its own root.
    pub fn branch_fork(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Option<BranchFork>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events \
                 WHERE session_id = ?1 AND category = ?2 AND published_at IS NOT NULL \
                 AND json_extract(envelope,'$.payload.branchId')=?3 ORDER BY row_id",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    session_id,
                    crate::recovery::category_name(Category::Branch),
                    branch_id
                ],
                |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, Option<String>>(2)?,
                    ))
                },
            )
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        let mut found: Option<BranchFork> = None;
        for (text, digest, published_at) in rows {
            let event = decode_envelope(&text, &digest, published_at.as_deref())?;
            let payload = match fork_payload(&event) {
                Some(payload) => payload,
                None => continue,
            };
            if payload.branch_id != branch_id {
                continue;
            }
            let fork = fork_from_payload(&event, &payload)?;
            if let Some(existing) = &found {
                if existing != &fork {
                    return Err(StoreError::BranchUnrecoverable {
                        branch_id: branch_id.to_string(),
                        reason: "fork_declaration_conflict",
                        detail: format!(
                            "branch {branch_id} is declared twice ({} and {}); one branch has \
                             one parent",
                            existing.declaration_event_id, fork.declaration_event_id
                        ),
                    });
                }
            }
            found = Some(fork);
        }
        Ok(found)
    }

    /// Read a bounded page in current-head lineage coordinates, never a superseded head.
    pub fn current_history_page(
        &self,
        identity: &Identity,
        before: Option<u64>,
        limit: u32,
    ) -> Result<(Vec<EventEnvelope>, bool, u64, u64), StoreError> {
        if identity.profile_id != self.profile_id() || !(1..=1000).contains(&limit) {
            return Err(StoreError::IllegalState(
                "invalid current history page scope or limit".into(),
            ));
        }
        let authority = || {
            let mut reader = self.reader()?;
            let snapshot = reader
                .transaction()
                .map_err(|error| classify_sqlite(&error))?;
            if Self::history_head(&snapshot, identity)?.as_deref()
                != Some(identity.branch_id.as_str())
            {
                return Err(StoreError::IllegalState("history head changed".into()));
            }
            crate::history_memory::visible_history_coordinate(&snapshot, identity)
        };
        let (through, version) = authority()?;
        let history = self.canonical_history_window(
            &identity.session_id,
            &identity.branch_id,
            limit + 1,
            before,
            true,
        )?;
        if authority()? != (through, version) {
            return Err(StoreError::IllegalState(
                "history visibility changed".into(),
            ));
        }
        let mut events = history.events;
        if events.iter().any(|event| {
            event.identity.profile_id != identity.profile_id
                || event.identity.backend_id != identity.backend_id
        }) {
            return Err(StoreError::IllegalState(
                "history lineage crossed its owner scope".into(),
            ));
        }
        let more = events.len() > limit as usize;
        if more {
            events.remove(0);
        }
        Ok((events, more, through, version))
    }

    /// The history `branch_id` really has, newest `window` records of it.
    ///
    /// `window` is an I/O ceiling, not a conversation limit: `0` reads the whole
    /// lineage, and a window that cuts the head says so (`truncated_before`) instead of
    /// pretending the older records never existed.
    pub fn canonical_history(
        &self,
        session_id: &str,
        branch_id: &str,
        window: u32,
    ) -> Result<CanonicalHistory, StoreError> {
        self.canonical_history_before(session_id, branch_id, window, None)
    }

    pub(crate) fn canonical_history_before(
        &self,
        session_id: &str,
        branch_id: &str,
        window: u32,
        before: Option<u64>,
    ) -> Result<CanonicalHistory, StoreError> {
        self.canonical_history_window(session_id, branch_id, window, before, false)
    }

    fn canonical_history_window(
        &self,
        session_id: &str,
        branch_id: &str,
        window: u32,
        before: Option<u64>,
        visible_page: bool,
    ) -> Result<CanonicalHistory, StoreError> {
        let forks = self.lineage(session_id, branch_id)?;
        let root = forks
            .first()
            .map(|fork| fork.parent_branch_id.clone())
            .unwrap_or_else(|| branch_id.to_string());
        // The chain root-first: the root itself, then one segment per fork.
        let mut chain: Vec<String> = vec![root];
        for fork in &forks {
            chain.push(fork.branch_id.clone());
        }
        // The cut each non-leaf segment stops at.
        let mut cuts: Vec<Option<u64>> = forks
            .iter()
            .map(|fork| Some(fork.forked_at_sequence))
            .collect();
        cuts.push(None);

        let mut segments: Vec<LineageSegment> = Vec::with_capacity(chain.len());
        let mut offset = 0u64;
        for (index, segment_branch) in chain.iter().enumerate() {
            let cut = cuts[index];
            if cut == Some(0) {
                // Taking back the first message a forked branch itself sent: this branch
                // contributes none of its own records, and what stands in front of it is the
                // prefix it inherited. The chain still applies — which is the whole reason
                // this is a segment and not a shorter lineage.
                segments.push(LineageSegment {
                    branch_id: segment_branch.clone(),
                    inherited_through: cut,
                    retained_from: 0,
                    last_sequence: 0,
                    first_position: offset + 1,
                    records: 0,
                });
                continue;
            }
            let span = self.segment_span(session_id, segment_branch, cut)?;
            if span.is_none() && cut.is_none() {
                // The branch on the end of the chain has written nothing yet: that is the
                // state a fork is in *before* the user resends, and reading the branch then
                // must answer "the prefix it inherited", not "the branch is broken".
                segments.push(LineageSegment {
                    branch_id: segment_branch.clone(),
                    inherited_through: None,
                    retained_from: 0,
                    last_sequence: 0,
                    first_position: offset + 1,
                    records: 0,
                });
                continue;
            }
            let Some((retained_from, last_sequence, records)) = span else {
                return Err(StoreError::BranchUnrecoverable {
                    branch_id: branch_id.to_string(),
                    reason: "parent_absent",
                    detail: format!(
                        "branch {segment_branch} has no published records{}: there is no \
                         history to inherit at this cut",
                        cut.map(|cut| format!(" through sequence {cut}"))
                            .unwrap_or_default()
                    ),
                });
            };
            let page_last = before.map_or(last_sequence, |position| {
                last_sequence.min(position.saturating_sub(offset).saturating_sub(1))
            });
            segments.push(LineageSegment {
                branch_id: segment_branch.clone(),
                inherited_through: cut,
                retained_from,
                last_sequence: page_last,
                first_position: offset + retained_from,
                records: if before.is_some() {
                    page_last
                        .saturating_add(1)
                        .saturating_sub(retained_from)
                        .min(records)
                } else {
                    records
                },
            });
            offset = offset.saturating_add(last_sequence);
        }

        if visible_page {
            // Spend the budget on visible rows, not positions. Retention and clear
            // can leave gaps, and hidden rows must not consume the look-ahead slot.
            let mut events = Vec::new();
            for segment in segments.iter().rev() {
                let remaining = window as usize - events.len();
                if remaining == 0 {
                    break;
                }
                if segment.records == 0 {
                    continue;
                }
                let reader = self.reader()?;
                let mut statement = reader
                    .prepare(
                        "SELECT envelope, row_digest, published_at FROM visible_history_events
                     WHERE session_id=?1 AND branch_id=?2 AND sequence<=?3
                     ORDER BY sequence DESC LIMIT ?4",
                    )
                    .map_err(|error| classify_sqlite(&error))?;
                let mut rows = statement
                    .query(rusqlite::params![
                        session_id,
                        segment.branch_id,
                        segment.last_sequence,
                        remaining as u32,
                    ])
                    .map_err(|error| classify_sqlite(&error))?;
                let shift = segment.first_position - segment.retained_from;
                while let Some(row) = rows.next().map_err(|error| classify_sqlite(&error))? {
                    let (text, digest, published): (String, String, String) = (
                        row.get(0).map_err(|error| classify_sqlite(&error))?,
                        row.get(1).map_err(|error| classify_sqlite(&error))?,
                        row.get(2).map_err(|error| classify_sqlite(&error))?,
                    );
                    let mut event = decode_envelope(&text, &digest, Some(&published))?;
                    event.sequence += shift;
                    events.push(event);
                }
            }
            events.reverse();
            return Ok(CanonicalHistory {
                branch_id: branch_id.to_string(),
                events,
                segments,
                forks,
                truncated_before: false,
                earlier_compaction: None,
            });
        }

        // Take the newest `window` records, walking the chain from the leaf backwards so
        // the read is bounded by the window and not by the length of the log.
        let mut budget = if window == 0 { u64::MAX } else { window as u64 };
        let mut take: Vec<u64> = vec![0; segments.len()];
        for index in (0..segments.len()).rev() {
            let wanted = segments[index].records.min(budget);
            take[index] = wanted;
            budget -= wanted;
            if budget == 0 {
                break;
            }
        }
        let truncated_before = segments
            .iter()
            .zip(take.iter())
            .any(|(segment, taken)| *taken < segment.records)
            || segments
                .first()
                .map(|segment| segment.retained_from > 1)
                .unwrap_or(false);

        let mut events: Vec<EventEnvelope> = Vec::new();
        for (index, segment) in segments.iter().enumerate() {
            let wanted = take[index];
            if wanted == 0 {
                continue;
            }
            let limit = u32::try_from(wanted).unwrap_or(u32::MAX);
            let mut records = self.read_visible_events(
                session_id,
                &segment.branch_id,
                segment.last_sequence - wanted + 1,
                limit,
            )?;
            if (records.len() as u64) < wanted && wanted < segment.records {
                // A sequence is missing inside the segment (a torn log, which the log's own
                // readers report rather than hide), so "wanted records back from
                // last - wanted + 1" is not the range that holds them. Ask the log where the
                // newest `wanted` really start instead of shortening the history.
                let floor = self.nth_newest_sequence(
                    session_id,
                    &segment.branch_id,
                    segment.last_sequence,
                    wanted,
                )?;
                records = self.read_visible_events(session_id, &segment.branch_id, floor, limit)?;
            }
            // Visibility may hide rows from the requested range. Never fill those
            // slots with records above the page boundary or an ancestor's fork cut.
            records.retain(|event| event.sequence <= segment.last_sequence);
            let shift = segment.first_position - segment.retained_from;
            for event in &mut records {
                event.sequence += shift;
            }
            events.append(&mut records);
        }

        let earlier_compaction = if truncated_before {
            let first_position = events
                .first()
                .map(|event| event.sequence)
                .unwrap_or(u64::MAX);
            self.newest_compaction_below(session_id, &segments, first_position)?
        } else {
            None
        };

        Ok(CanonicalHistory {
            branch_id: branch_id.to_string(),
            events,
            segments,
            forks,
            truncated_before,
            earlier_compaction,
        })
    }

    /// Root-first chain of the forks that lead to `branch_id`.
    fn lineage(&self, session_id: &str, branch_id: &str) -> Result<Vec<BranchFork>, StoreError> {
        let mut chain: Vec<BranchFork> = Vec::new();
        let mut current = branch_id.to_string();
        let mut seen: BTreeSet<String> = BTreeSet::new();
        loop {
            if !seen.insert(current.clone()) {
                return Err(StoreError::BranchUnrecoverable {
                    branch_id: branch_id.to_string(),
                    reason: "fork_cycle",
                    detail: format!("the fork chain revisits branch {current}"),
                });
            }
            if chain.len() >= MAX_LINEAGE_DEPTH {
                return Err(StoreError::BranchUnrecoverable {
                    branch_id: branch_id.to_string(),
                    reason: "lineage_too_deep",
                    detail: format!(
                        "the fork chain is deeper than {MAX_LINEAGE_DEPTH} hops; refusing to \
                         walk an unbounded lineage"
                    ),
                });
            }
            let Some(fork) = self.branch_fork(session_id, &current)? else {
                break;
            };
            self.verify_fork_anchor(session_id, &fork)?;
            current = fork.parent_branch_id.clone();
            chain.push(fork);
        }
        chain.reverse();
        Ok(chain)
    }

    /// Re-establishes the cut a stored fork claims.
    ///
    /// Every read re-checks it rather than trusting the record: a fork whose anchor is
    /// gone (pruned, never published, or written against another branch) cannot be
    /// turned into history, and "close enough" was exactly the failure mode the anchor
    /// fields exist to prevent.
    fn verify_fork_anchor(&self, session_id: &str, fork: &BranchFork) -> Result<(), StoreError> {
        let unrecoverable =
            |reason: &'static str, detail: String| StoreError::BranchUnrecoverable {
                branch_id: fork.branch_id.clone(),
                reason,
                detail,
            };
        let anchor = self.event_by_id(&fork.anchor_event_id)?.ok_or_else(|| {
            unrecoverable(
                "anchor_missing",
                format!(
                    "record {} (the anchor of branch {}) is not in this store: the cut cannot \
                     be re-established, so the branch's history cannot be rebuilt",
                    fork.anchor_event_id, fork.branch_id
                ),
            )
        })?;
        if anchor.watermark.published_at.is_none() {
            return Err(unrecoverable(
                "anchor_unpublished",
                format!(
                    "record {} is not published, so it is not history branch {} may inherit",
                    fork.anchor_event_id, fork.branch_id
                ),
            ));
        }
        if anchor.identity.session_id != session_id
            || anchor.identity.branch_id != fork.parent_branch_id
        {
            return Err(unrecoverable(
                "anchor_foreign",
                format!(
                    "record {} belongs to branch {}, but the fork names {} as its parent",
                    fork.anchor_event_id, anchor.identity.branch_id, fork.parent_branch_id
                ),
            ));
        }
        if anchor.category != Category::UserIntent {
            return Err(unrecoverable(
                "anchor_not_a_user_message",
                format!(
                    "record {} is a {}, not the user message the fork claims to sit in front of",
                    fork.anchor_event_id,
                    crate::recovery::category_name(anchor.category)
                ),
            ));
        }
        if anchor.sequence != fork.anchor_sequence
            || fork.forked_at_sequence + 1 != fork.anchor_sequence
        {
            return Err(unrecoverable(
                "cut_mismatch",
                format!(
                    "record {} is at sequence {}, the fork says anchor {} and cut {}: the cut \
                     is not one record in front of the anchor",
                    fork.anchor_event_id,
                    anchor.sequence,
                    fork.anchor_sequence,
                    fork.forked_at_sequence
                ),
            ));
        }
        let anchor_turn = anchor.identity.turn_id.clone().unwrap_or_default();
        if !anchor_turn.is_empty() && anchor_turn != fork.from_turn_id {
            return Err(unrecoverable(
                "anchor_turn_mismatch",
                format!(
                    "record {} belongs to turn {anchor_turn}, but the fork blames {}",
                    fork.anchor_event_id, fork.from_turn_id
                ),
            ));
        }
        if fork.forked_at_sequence == 0 {
            // The anchor is the parent branch's own first record, so there is no pruned
            // region below it to check. That the parent really has a prefix in front of it is
            // decided where the record is written (`record_branch_fork`) and re-checked by
            // the walk, which refuses a chain that turns out to inherit nothing.
            return Ok(());
        }
        let floor = self.retention_floor(session_id, &fork.parent_branch_id)?;
        if fork.forked_at_sequence < floor {
            return Err(unrecoverable(
                "cut_below_retention_floor",
                format!(
                    "branch {} keeps its records from {floor}, so the cut at {} is no longer \
                     in the log",
                    fork.parent_branch_id, fork.forked_at_sequence
                ),
            ));
        }
        Ok(())
    }

    /// The sequence of the `nth` newest published record at or below `through`.
    ///
    /// Used only when a segment is not contiguous: with gaps the arithmetic lower bound of a
    /// window ("last - wanted + 1") names a sequence that does not exist, and a plain read
    /// from there returns fewer rows than the window asked for.
    fn nth_newest_sequence(
        &self,
        session_id: &str,
        branch_id: &str,
        through: u64,
        nth: u64,
    ) -> Result<u64, StoreError> {
        let reader = self.reader()?;
        let offset = nth.saturating_sub(1);
        let sequence: Option<i64> = reader
            .query_row(
                "SELECT sequence FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND published_at IS NOT NULL \
                 AND sequence <= ?3 ORDER BY sequence DESC LIMIT 1 OFFSET ?4",
                rusqlite::params![session_id, branch_id, through as i64, offset as i64],
                |row| row.get(0),
            )
            .ok();
        Ok(sequence.map(|value| value.max(1) as u64).unwrap_or(1))
    }

    /// `(oldest retained, newest published, count)` for one segment, `None` when empty.
    fn segment_span(
        &self,
        session_id: &str,
        branch_id: &str,
        through: Option<u64>,
    ) -> Result<Option<(u64, u64, u64)>, StoreError> {
        let reader = self.reader()?;
        let ceiling = through.map(|value| value as i64).unwrap_or(i64::MAX);
        let row: (Option<i64>, Option<i64>, i64) = reader
            .query_row(
                "SELECT MIN(sequence), MAX(sequence), COUNT(*) FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND published_at IS NOT NULL \
                   AND sequence <= ?3",
                rusqlite::params![session_id, branch_id, ceiling],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .map_err(|error| classify_sqlite(&error))?;
        match (row.0, row.1, row.2) {
            (Some(first), Some(last), count) if count > 0 => {
                let first = first.max(1) as u64;
                let last = last.max(1) as u64;
                // A cut that claims records the parent does not have is not a cut: the
                // branch it would inherit never existed the way the record says.
                if let Some(through) = through {
                    if last < through {
                        return Err(StoreError::BranchUnrecoverable {
                            branch_id: branch_id.to_string(),
                            reason: "cut_above_parent",
                            detail: format!(
                                "the fork claims to inherit branch {branch_id} through \
                                 sequence {through}, but its newest published record is {last}"
                            ),
                        });
                    }
                }
                Ok(Some((first, last, count as u64)))
            }
            _ => Ok(None),
        }
    }

    /// The newest `context_compaction` record below `position`, in lineage positions.
    fn newest_compaction_below(
        &self,
        session_id: &str,
        segments: &[LineageSegment],
        position: u64,
    ) -> Result<Option<EventEnvelope>, StoreError> {
        let mut best: Option<EventEnvelope> = None;
        for segment in segments {
            let shift = segment.first_position - segment.retained_from;
            if segment.first_position >= position {
                continue;
            }
            // The newest compaction this segment holds below the window's first record.
            let ceiling = position.saturating_sub(shift).saturating_sub(1);
            if ceiling < segment.retained_from {
                continue;
            }
            let reader = self.reader()?;
            let mut statement = reader
                .prepare(
                    "SELECT envelope, row_digest, published_at FROM visible_history_events \
                     WHERE session_id = ?1 AND branch_id = ?2 AND category = ?3 \
                       AND sequence >= ?4 AND sequence <= ?5 ORDER BY sequence DESC LIMIT 1",
                )
                .map_err(|error| classify_sqlite(&error))?;
            let mut rows = statement
                .query_map(
                    rusqlite::params![
                        session_id,
                        segment.branch_id,
                        crate::recovery::category_name(Category::ContextCompaction),
                        segment.retained_from as i64,
                        ceiling.min(segment.last_sequence) as i64
                    ],
                    |row| {
                        Ok((
                            row.get::<_, String>(0)?,
                            row.get::<_, String>(1)?,
                            row.get::<_, Option<String>>(2)?,
                        ))
                    },
                )
                .map_err(|error| classify_sqlite(&error))?;
            let row = rows
                .next()
                .transpose()
                .map_err(|error| classify_sqlite(&error))?;
            drop(rows);
            drop(statement);
            drop(reader);
            if let Some(row) = row {
                let mut event = decode_envelope(&row.0, &row.1, row.2.as_deref())?;
                event.sequence += shift;
                if best
                    .as_ref()
                    .map(|existing| event.sequence > existing.sequence)
                    .unwrap_or(true)
                {
                    best = Some(event);
                }
            }
        }
        Ok(best)
    }

    /// `(published through, unpublished count)` for one branch.
    fn parent_watermarks(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<(u64, u64), StoreError> {
        let reader = self.reader()?;
        let published: i64 = reader
            .query_row(
                "SELECT COALESCE(MAX(sequence), 0) FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND published_at IS NOT NULL",
                rusqlite::params![session_id, branch_id],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        let unsettled: i64 = reader
            .query_row(
                "SELECT COUNT(*) FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND published_at IS NULL",
                rusqlite::params![session_id, branch_id],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        Ok((published.max(0) as u64, unsettled.max(0) as u64))
    }

    /// Another branch already forked from the same `(parent, cut)`, if there is one.
    fn competing_head(
        &self,
        session_id: &str,
        parent_branch_id: &str,
        cut: u64,
        branch_id: &str,
    ) -> Result<Option<String>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND category = ?3 \
                   AND published_at IS NOT NULL ORDER BY row_id",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    session_id,
                    parent_branch_id,
                    crate::recovery::category_name(Category::Branch)
                ],
                |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, Option<String>>(2)?,
                    ))
                },
            )
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        for (text, digest, published_at) in rows {
            let event = decode_envelope(&text, &digest, published_at.as_deref())?;
            let Some(payload) = fork_payload(&event) else {
                continue;
            };
            if payload.forked_at_sequence == cut
                && payload.branch_id != branch_id
                && payload.branch_id != parent_branch_id
            {
                return Ok(Some(payload.branch_id));
            }
        }
        Ok(None)
    }
}

/// The typed payload of a `branch` record, or `None` when the record does not carry one.
fn fork_payload(event: &EventEnvelope) -> Option<BranchForkPayload> {
    if event.category != Category::Branch {
        return None;
    }
    serde_json::from_value::<BranchForkPayload>(event.payload.clone()).ok()
}

fn fork_from_payload(
    event: &EventEnvelope,
    payload: &BranchForkPayload,
) -> Result<BranchFork, StoreError> {
    validate_event(event).map_err(|error| StoreError::IllegalState(error.to_string()))?;
    Ok(BranchFork {
        branch_id: payload.branch_id.clone(),
        parent_branch_id: payload.parent_branch_id.clone(),
        forked_at_sequence: payload.forked_at_sequence,
        anchor_event_id: payload.anchor_event_id.clone(),
        anchor_sequence: payload.anchor_sequence,
        from_turn_id: payload.from_turn_id.clone(),
        reason: payload.reason.as_str().to_string(),
        actor: payload.actor.as_str().to_string(),
        declaration_event_id: event.event_id.clone(),
        declaration_sequence: event.sequence,
        declared_at: event.recorded_at.clone(),
    })
}

fn fork_from_record(event: &EventEnvelope) -> Result<BranchFork, StoreError> {
    let payload = fork_payload(event).ok_or_else(|| {
        StoreError::IllegalState(format!("record {} is not a branch record", event.event_id))
    })?;
    fork_from_payload(event, &payload)
}
