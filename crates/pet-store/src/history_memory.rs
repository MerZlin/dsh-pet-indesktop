use super::{
    c4_revocation, classify_sqlite,
    history_proof::{self, ExcerptRead, Scope, Source},
    recovery, Store, StoreError,
};
use pet_kernel::Identity;
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};

const HISTORY_WINDOW: u32 = 512;
const MAX_SOURCES: usize = 48;
/// A paged read examines at most this many candidates before returning a resume cursor,
/// even when every candidate fails and none is signed.
const MAX_PAGE_EXAMINED: usize = 64;
/// Total declared bytes one paged read may charge for. Reads are charged `size + 1`
/// before they happen, so this is an upper bound independent of how many succeed.
const MAX_PAGE_READ_BYTES: u64 = 4 * 1024 * 1024;
const MAX_PAGE_EVENTS: u32 = 512;
/// The most refusals one paged reply names back. The records themselves are unbounded per
/// confirmed-bad source (each costs one audit row); a reply only ever carries this many, and
/// a client that needs more reads again.
const MAX_REJECTED_SOURCES: usize = 64;

pub(super) fn ensure_change_boundary(connection: &rusqlite::Connection) -> Result<(), StoreError> {
    connection.execute_batch("BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS c4_change_boundaries (
            change_seq INTEGER PRIMARY KEY, through_row_id INTEGER NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS c4_memory_change_boundary AFTER INSERT ON memory_changes
        WHEN NEW.operation IN ('archive','forget','purge') AND NEW.status_after IN ('archived','deleted')
        BEGIN
            INSERT INTO c4_change_boundaries VALUES (NEW.seq, (SELECT COALESCE(MAX(row_id),0) FROM events));
        END;
        INSERT OR IGNORE INTO c4_change_boundaries
            SELECT seq, (SELECT COALESCE(MAX(row_id),0) FROM events) FROM memory_changes
            WHERE operation IN ('archive','forget','purge') AND status_after IN ('archived','deleted');
        COMMIT;").map_err(|error| classify_sqlite(&error))
}

#[derive(Clone, Copy)]
pub struct HistoryPage {
    pub before: Option<u64>,
    pub limit: Option<usize>,
}

/// What the authority says about one projected C4 row in this attempt.
///
/// `Unavailable` is deliberately not a denial: the same registered source may be readable
/// on the next projection or the next POST, so the caller withholds the row now and does
/// not remember it as refused for the rest of the turn.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ApplicationVerdict {
    Allow,
    Deny,
    Unavailable,
}

pub(crate) const INVALIDATION: &str = "history_memory_invalidated";

pub(crate) fn visible_history_coordinate(
    conn: &rusqlite::Connection,
    identity: &Identity,
) -> Result<(u64, u64), StoreError> {
    let latest: Option<(u64, String)> = conn
        .query_row(
            "SELECT audit_id, detail FROM recovery_audit
         WHERE kind=?1 AND json_extract(detail,'$.sessionId')=?2
         AND json_extract(detail,'$.profileId')=?3 AND json_extract(detail,'$.backendId')=?4
         ORDER BY audit_id DESC LIMIT 1",
            params![
                INVALIDATION,
                identity.session_id,
                identity.profile_id,
                identity.backend_id
            ],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let (audit_version, cutoff) = match latest {
        Some((revision, detail)) => {
            let detail: Value = serde_json::from_str(&detail)
                .map_err(|error| StoreError::IllegalState(error.to_string()))?;
            let row_id = detail["throughRowId"]
                .as_u64()
                .filter(|row| *row <= i64::MAX as u64)
                .ok_or_else(|| {
                    StoreError::IllegalState(
                        "historical invalidation watermark is unreadable".into(),
                    )
                })?;
            let cutoffs = detail["branchCutoffs"].as_object().ok_or_else(|| {
                StoreError::IllegalState(
                    "historical invalidation lacks branch coordinates; visible head is unknown"
                        .into(),
                )
            })?;
            let cutoff = match cutoffs.get(&identity.branch_id) {
                Some(value) => value
                    .as_u64()
                    .filter(|sequence| *sequence < i64::MAX as u64),
                None if empty_fork_at(conn, identity, row_id)? => Some(0),
                None => None,
            }
            .ok_or_else(unknown_history_coordinate)?;
            (revision, cutoff)
        }
        None => (0, 0),
    };
    let (fork_row, fork_sequence): (u64, u64) = conn.query_row(
        "SELECT row_id, sequence FROM events WHERE session_id=?1 AND branch_id=?2
         AND category='branch' AND published_at IS NOT NULL
         AND json_extract(envelope,'$.identity.profileId')=?3
         AND json_extract(envelope,'$.identity.backendId')=?4
         AND json_extract(envelope,'$.payload.reason') IN ('undo','retry') ORDER BY sequence DESC LIMIT 1",
        params![identity.session_id, identity.branch_id, identity.profile_id, identity.backend_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional().map_err(|error| classify_sqlite(&error))?.unwrap_or_default();
    Ok((
        cutoff.max(fork_sequence),
        audit_version.saturating_add(fork_row),
    ))
}

fn unknown_history_coordinate() -> StoreError {
    StoreError::IllegalState("historical invalidation coordinate was pruned or ambiguous".into())
}

fn empty_default_root(
    conn: &rusqlite::Connection,
    identity: &Identity,
) -> Result<bool, StoreError> {
    if identity.branch_id != "branch:main" {
        return Ok(false);
    }
    conn.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM events WHERE session_id=?1
                 AND (branch_id=?2 OR (category='branch' AND json_extract(envelope,'$.payload.branchId')=?2)))
             AND NOT EXISTS(SELECT 1 FROM retention_floors WHERE session_id=?1 AND branch_id=?2)",
        params![identity.session_id, identity.branch_id],
        |row| row.get(0),
    ).map_err(|error| classify_sqlite(&error))
}

fn empty_fork_at(
    conn: &rusqlite::Connection,
    identity: &Identity,
    watermark: u64,
) -> Result<bool, StoreError> {
    let Some(declaration) = crate::branch::recall_declaration_row(conn, identity)? else {
        return Ok(false);
    };
    let first: Option<(u64, u64)> = conn.query_row(
        "SELECT row_id, sequence FROM events WHERE session_id=?1 AND branch_id=?2 ORDER BY sequence LIMIT 1",
        params![identity.session_id, identity.branch_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional().map_err(|error| classify_sqlite(&error))?;
    // The parent declaration and the first local record have distinct row IDs. A
    // retention floor cannot date deleted local records, so it cannot prove emptiness.
    if crate::retention::read_floor(conn, &identity.session_id, &identity.branch_id)? != 0 {
        return Ok(false);
    }
    Ok(first.is_none_or(|(row, sequence)| sequence == 1 && row > watermark.max(declaration)))
}

pub(super) fn boundary(
    connection: &rusqlite::Connection,
    profile: &str,
    backend: &str,
    session: &str,
) -> Result<(i64, bool), StoreError> {
    connection.query_row(
        "SELECT floor,deleted FROM history_boundaries WHERE profile_id=?1 AND backend_id=?2 AND session_id=?3",
        params![profile, backend, session], |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional().map(|row| row.unwrap_or_default()).map_err(|error| classify_sqlite(&error))
}

fn fact_boundary(
    conn: &rusqlite::Connection,
    identity: &Identity,
    workspace: &str,
    persona: &str,
) -> Result<(i64, i64), StoreError> {
    conn.query_row(
        "SELECT COALESCE(MAX(c.seq),0), COALESCE(MAX(b.through_row_id),0)
         FROM memory_changes c JOIN memory_entries m ON m.id=c.entry_id
         JOIN c4_change_boundaries b ON b.change_seq=c.seq
         WHERE c.user_profile_id=?1 AND m.user_profile_id=?1
         AND (m.scope='user' OR (m.scope='workspace' AND m.scope_id=?2)
         OR (m.scope='persona' AND m.scope_id=?3) OR (m.scope='session' AND m.scope_id=?4))",
        params![identity.profile_id, workspace, persona, identity.session_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )
    .map_err(|error| classify_sqlite(&error))
}

fn proof_scope<'a>(
    conn: &rusqlite::Connection,
    identity: &'a Identity,
    workspace: &'a str,
    persona: &'a str,
) -> Result<Scope<'a>, StoreError> {
    let (history_floor, _) = boundary(
        conn,
        &identity.profile_id,
        &identity.backend_id,
        &identity.session_id,
    )?;
    let history_revision = conn
        .query_row(
            "SELECT COALESCE(MAX(audit_id),0) FROM recovery_audit WHERE kind=?1
         AND json_extract(detail,'$.sessionId')=?2 AND json_extract(detail,'$.profileId')=?3
         AND json_extract(detail,'$.backendId')=?4",
            params![
                INVALIDATION,
                identity.session_id,
                identity.profile_id,
                identity.backend_id
            ],
            |row| row.get(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    let declaration = crate::branch::recall_declaration_row(conn, identity)?;
    let (fact_revision, forget_floor) = fact_boundary(conn, identity, workspace, persona)?;
    Ok(Scope {
        identity,
        workspace,
        persona,
        history_floor,
        history_revision,
        declaration,
        fact_revision,
        forget_floor,
    })
}

/// The branches a proof may name, each with the sequence it is inherited through.
///
/// One implementation for every observation point: a source is accepted only if its branch
/// is the live branch or an ancestor at or below the fork cut.
/// One fork declaration as the proof-lineage walk reads it.
struct ProofForkRow {
    parent: String,
    cut: Option<i64>,
    anchor_branch: Option<String>,
    anchor_sequence: Option<i64>,
    child: String,
}

impl ProofForkRow {
    fn read(row: &rusqlite::Row<'_>) -> rusqlite::Result<ProofForkRow> {
        Ok(ProofForkRow {
            parent: row.get(0)?,
            cut: row.get(1)?,
            anchor_branch: row.get(2)?,
            anchor_sequence: row.get(3)?,
            child: row.get(4)?,
        })
    }
}

fn proof_lineage(
    connection: &rusqlite::Connection,
    identity: &Identity,
    declaration: bool,
) -> Result<Vec<(String, u64)>, StoreError> {
    let leaf_through = i64::MAX as u64;
    if !declaration {
        return Ok(vec![(identity.branch_id.clone(), leaf_through)]);
    }

    let mut branches_leaf_first: Vec<String> = vec![identity.branch_id.clone()];
    let mut cuts_leaf_first: Vec<u64> = Vec::new();
    let mut ancestor_anchors: Vec<(String, u64, String)> = Vec::new();
    let mut statement = connection
        .prepare(
            "SELECT branch_id,
                    json_extract(envelope,'$.payload.forkedAtSequence'),
                    json_extract(envelope,'$.payload.anchorBranchId'),
                    json_extract(envelope,'$.payload.anchorSequence'),
                    json_extract(envelope,'$.payload.branchId')
             FROM events WHERE session_id=?1 AND category='branch' AND published_at IS NOT NULL
             AND json_extract(envelope,'$.payload.branchId')=?2",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let mut complete = false;
    // Same cap as `branch::lineage`: a fork chain is not allowed to be unbounded, so a
    // cyclic or absurdly deep declaration fails closed instead of looping here.
    for _ in 0..=crate::branch::MAX_LINEAGE_DEPTH {
        let current = branches_leaf_first
            .last()
            .expect("the live branch is always present")
            .clone();
        let row = statement
            .query_row(params![identity.session_id, current], ProofForkRow::read)
            .optional()
            .map_err(|error| classify_sqlite(&error))?;
        let Some(ProofForkRow {
            parent,
            cut,
            anchor_branch,
            anchor_sequence,
            child,
        }) = row
        else {
            complete = true;
            break;
        };
        let cut = cut
            .and_then(|value| u64::try_from(value).ok())
            .ok_or_else(|| {
                StoreError::IllegalState("fork cut is not an unsigned sequence".into())
            })?;
        if let (Some(anchor_branch), Some(anchor_sequence)) = (anchor_branch, anchor_sequence) {
            let anchor_sequence = u64::try_from(anchor_sequence).map_err(|_| {
                StoreError::IllegalState("fork anchor sequence is not unsigned".into())
            })?;
            ancestor_anchors.push((anchor_branch, anchor_sequence, child));
        }
        cuts_leaf_first.push(cut);
        branches_leaf_first.push(parent);
    }
    if !complete {
        return Err(StoreError::BranchUnrecoverable {
            branch_id: identity.branch_id.clone(),
            reason: "lineage_too_deep",
            detail: format!(
                "the fork chain is deeper than {} hops; refusing to walk an unbounded lineage",
                crate::branch::MAX_LINEAGE_DEPTH
            ),
        });
    }

    let branches: Vec<String> = branches_leaf_first.into_iter().rev().collect();
    let local_cuts: Vec<Option<u64>> = cuts_leaf_first
        .into_iter()
        .rev()
        .map(Some)
        .chain(std::iter::once(None))
        .collect();
    let ancestor_caps = crate::branch::ancestor_anchor_caps(&branches, &ancestor_anchors);
    let effective: Vec<u64> = local_cuts
        .into_iter()
        .zip(ancestor_caps)
        .map(|(cut, cap)| {
            let cut = cut.unwrap_or(leaf_through);
            cap.map_or(cut, |cap| cut.min(cap))
        })
        .collect();
    let mut lineage: Vec<(String, u64)> = branches.into_iter().zip(effective).collect();
    lineage.reverse();
    Ok(lineage)
}

/// The decision half of [`Store::c4_application_eligible`], run inside its transaction.
///
/// The second value says whether this call wrote a refusal, which is what the caller
/// needs to know at the commit seam. Every query failure is `Err` (fail closed); a single
/// unreadable original is only `Unavailable` for its own row.
fn review_application_rows(
    connection: &rusqlite::Connection,
    store: &Store,
    key: &[u8; 32],
    identity: &Identity,
    workspace: &str,
    persona: &str,
    rows: &[Value],
) -> Result<(Vec<ApplicationVerdict>, bool), StoreError> {
    let mut verdicts = vec![ApplicationVerdict::Deny; rows.len()];
    if workspace.is_empty()
        || persona.is_empty()
        || Store::history_head(connection, identity)?.as_deref()
            != Some(identity.branch_id.as_str())
    {
        return Ok((verdicts, false));
    }
    let scope = proof_scope(connection, identity, workspace, persona)?;
    let lineage = proof_lineage(connection, identity, scope.declaration.is_some())?;
    let retention =
        crate::retention::read_floor(connection, &identity.session_id, &identity.branch_id)?;
    let mut source = connection.prepare(
        "SELECT branch_id,sequence,row_id,envelope,row_digest,published_at FROM events WHERE event_id=?1",
    ).map_err(|error| classify_sqlite(&error))?;
    let mut recorded = false;
    for (row, verdict) in rows.iter().zip(&mut verdicts) {
        let (Some(event), Some(text), Some(proof)) = (
            row["key"].as_str(),
            row["text"].as_str(),
            row["sourceProof"].as_str(),
        ) else {
            continue;
        };
        if event.is_empty() || text.is_empty() || text.len() > 387 || proof.len() > 180 {
            continue;
        }
        let registered = source
            .query_row([event], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, u64>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, Option<String>>(5)?,
                ))
            })
            .optional()
            .map_err(|error| classify_sqlite(&error))?;
        let branch = registered
            .as_ref()
            .map_or(identity.branch_id.as_str(), |row| row.0.as_str());
        let Some((claims, tag)) = history_proof::unpack(proof, event, branch) else {
            continue;
        };
        if !scope.verifies(key, &claims, text, &tag) {
            continue;
        }
        // Authentication answered which row the proof speaks about; only now is a refusal
        // keyed by it read. A hit refuses the row for both `original` and `past-retention`
        // before any byte is read, so repairing the file cannot revive it.
        if c4_revocation::revoked(connection, &identity.profile_id, claims.row_id)? {
            continue;
        }
        *verdict = match (registered.as_ref(), row["sourceState"].as_str()) {
            (None, Some("past-retention")) => {
                if claims.sequence <= retention {
                    ApplicationVerdict::Allow
                } else {
                    ApplicationVerdict::Deny
                }
            }
            (
                Some((branch, sequence, row_id, envelope, digest, Some(published))),
                Some("original"),
            ) if *row_id == claims.row_id
                && *sequence == claims.sequence
                && lineage
                    .iter()
                    .any(|(member, through)| member == branch && sequence <= through)
                && *sequence
                    > crate::retention::read_floor(connection, &identity.session_id, branch)? =>
            {
                match recovery::decode_envelope(envelope, digest, Some(published)) {
                    Ok(event) => {
                        let reference = &event.payload["userTextRef"];
                        let registered_original = event.category
                            == pet_kernel::Category::UserIntent
                            && event.identity.session_id == identity.session_id
                            && event.identity.profile_id == identity.profile_id
                            && event.identity.backend_id == identity.backend_id
                            && event.identity.branch_id == *branch
                            && event.event_id == claims.event
                            && event.sequence == *sequence
                            && event.payload["workspaceId"] == workspace
                            && event.payload["personaId"] == persona
                            && event.payload["userTextVersion"] == 1
                            && reference["digest"] == claims.original;
                        if !registered_original {
                            ApplicationVerdict::Deny
                        } else {
                            match history_proof::read_excerpt(store.blobs(), reference) {
                                ExcerptRead::Verified(excerpt) if excerpt == text => {
                                    ApplicationVerdict::Allow
                                }
                                ExcerptRead::Verified(_) => ApplicationVerdict::Deny,
                                ExcerptRead::Mismatch => {
                                    c4_revocation::record(
                                        connection,
                                        identity,
                                        *row_id,
                                        &event.event_id,
                                        *sequence,
                                        branch,
                                    )?;
                                    recorded = true;
                                    ApplicationVerdict::Deny
                                }
                                // The reference is not usable evidence at all.
                                ExcerptRead::Unusable => ApplicationVerdict::Deny,
                                ExcerptRead::Unavailable => ApplicationVerdict::Unavailable,
                            }
                        }
                    }
                    Err(_) => ApplicationVerdict::Deny,
                }
            }
            _ => ApplicationVerdict::Deny,
        };
    }
    Ok((verdicts, recorded))
}

impl Store {
    /// Verify each projected row in the writer transaction that answers it.
    ///
    /// `Ok` is a verdict for every row. `Err` means the authority could not be asked at
    /// all: the caller must not turn that into a refusal this turn remembers, because the
    /// same read may answer on the next projection. The byte read, the registered-row
    /// check, the refusal lookup and any refusal write all settle in one transaction, so
    /// a commit failure is an error rather than a silent non-match.
    pub fn c4_application_eligible(
        &self,
        identity: &Identity,
        workspace: &str,
        persona: &str,
        rows: &[Value],
    ) -> Result<Vec<ApplicationVerdict>, StoreError> {
        if rows.len() > MAX_SOURCES {
            return Err(StoreError::IllegalState(format!(
                "C4 application block carries {} rows; at most {MAX_SOURCES} are reviewed",
                rows.len()
            )));
        }
        let identity = identity.clone();
        let workspace = workspace.to_owned();
        let persona = persona.to_owned();
        let rows = rows.to_vec();
        let key = self.inner.history_proof_key;
        let store = self.clone();
        self.inner.writer.run(move |connection| {
            let snapshot = connection
                .transaction()
                .map_err(|error| classify_sqlite(&error))?;
            let (verdicts, recorded) = review_application_rows(
                &snapshot, &store, &key, &identity, &workspace, &persona, &rows,
            )?;
            if recorded {
                crate::failpoint::hit(c4_revocation::C4_SOURCE_REVOCATION_BEFORE_COMMIT);
            }
            snapshot.commit().map_err(|error| classify_sqlite(&error))?;
            Ok(verdicts)
        })
    }

    pub fn recall_history_version(
        &self,
        identity: &Identity,
        sequence: u64,
    ) -> Result<u64, StoreError> {
        let reader = self.reader()?;
        let row_id: u64 = reader
            .query_row(
                "SELECT row_id FROM events WHERE session_id=?1 AND branch_id=?2 AND sequence=?3
             AND category='branch' AND published_at IS NOT NULL",
                params![identity.session_id, identity.branch_id, sequence],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        let audit_version: u64 = reader.query_row(
            "SELECT COALESCE(MAX(audit_id),0) FROM recovery_audit WHERE kind=?1
             AND json_extract(detail,'$.sessionId')=?2 AND json_extract(detail,'$.profileId')=?3
             AND json_extract(detail,'$.backendId')=?4 AND json_extract(detail,'$.throughRowId')<?5",
            params![INVALIDATION, identity.session_id, identity.profile_id, identity.backend_id, row_id],
            |row| row.get(0),
        ).map_err(|error| classify_sqlite(&error))?;
        Ok(audit_version.saturating_add(row_id))
    }

    pub fn fact_change_revision(
        &self,
        profile: &str,
        mutation: &str,
    ) -> Result<Option<u64>, StoreError> {
        self.reader()?.query_row(
            "SELECT c.seq FROM memory_changes c JOIN c4_change_boundaries b ON b.change_seq=c.seq
             WHERE c.user_profile_id=?1 AND c.mutation_id=?2",
            params![profile, mutation], |row| row.get(0),
        ).optional().map_err(|error| classify_sqlite(&error))
    }

    pub fn history_boundary(&self, identity: &Identity) -> Result<(i64, bool), StoreError> {
        boundary(
            &*self.reader()?,
            &identity.profile_id,
            &identity.backend_id,
            &identity.session_id,
        )
    }

    pub fn invalidate_history_memory(
        &self,
        identity: &Identity,
        mode: &str,
    ) -> Result<Value, StoreError> {
        let identity = identity.clone();
        let mode = mode.to_string();
        self.inner.writer.run(move |connection| {
            let transaction = connection.transaction().map_err(|error| classify_sqlite(&error))?;
            let legacy = crate::tasks::record_legacy_lane_boundaries_in_tx(
                &transaction,
                &identity,
                &mode,
            )?;
            let watermark: u64 = transaction.query_row(
                "SELECT COALESCE(MAX(row_id), 0) FROM events WHERE session_id=?1 \
                 AND json_extract(envelope,'$.identity.profileId')=?2 \
                 AND json_extract(envelope,'$.identity.backendId')=?3",
                params![identity.session_id, identity.profile_id, identity.backend_id], |row| row.get(0),
            ).map_err(|error| classify_sqlite(&error))?;
            let mut cutoffs: std::collections::BTreeMap<String, u64> = {
                let mut statement = transaction.prepare(
                    "SELECT branch_id, MAX(sequence) FROM events WHERE session_id=?1
                     AND json_extract(envelope,'$.identity.profileId')=?2
                     AND json_extract(envelope,'$.identity.backendId')=?3 GROUP BY branch_id"
                ).map_err(|error| classify_sqlite(&error))?;
                let rows = statement.query_map(params![identity.session_id, identity.profile_id,
                    identity.backend_id], |row| Ok((row.get(0)?, row.get(1)?)))
                    .map_err(|error| classify_sqlite(&error))?;
                rows.collect::<Result<_, _>>().map_err(|error| classify_sqlite(&error))?
            };
            let head = Store::history_head(&transaction, &identity)?;
            for branch in std::iter::once(&identity.branch_id).chain(head.as_ref()) {
                if cutoffs.contains_key(branch) {
                    continue;
                }
                let scoped = Identity { branch_id: branch.clone(), ..identity.clone() };
                if crate::tasks::branch_is_cleared_legacy_lane_only(
                    &transaction,
                    &identity,
                    branch,
                    &legacy.backends,
                )? {
                    cutoffs.insert(branch.clone(), 0);
                    continue;
                }
                if !empty_default_root(&transaction, &scoped)?
                    && !empty_fork_at(&transaction, &scoped, watermark)?
                {
                    return Err(unknown_history_coordinate());
                }
                cutoffs.insert(branch.clone(), 0);
            }
            let legacy_index_through = crate::tasks::legacy_result_index_cutoff_in_tx(
                &transaction,
                &identity.session_id,
            )?;
            recovery::record_audit(&transaction, INVALIDATION, &json!({
                "sessionId": identity.session_id, "profileId": identity.profile_id,
                "backendId": identity.backend_id, "throughRowId": watermark, "mode": mode,
                "branchCutoffs": cutoffs,
                "legacyIndexThroughRowId": legacy_index_through,
            }))?;
            // The new floor is in this same transaction, so a refusal whose row it has
            // passed is removed atomically with the record that proves it can never be
            // named by a proof again. A row above the watermark keeps its refusal.
            c4_revocation::cleanup(&transaction, &identity.profile_id, c4_revocation::CLEANUP_LIMIT)?;
            let mut coordinates = serde_json::Map::new();
            for branch in cutoffs.keys() {
                let scoped = Identity { branch_id: branch.clone(), ..identity.clone() };
                let (through, version) = visible_history_coordinate(&transaction, &scoped)?;
                coordinates.insert(branch.clone(), json!({"visibleThroughSequence":through,"historyVersion":version}));
            }
            let own = coordinates.get(&identity.branch_id).cloned().ok_or_else(unknown_history_coordinate)?;
            crate::failpoint::hit(crate::tasks::HISTORY_CLEAR_BEFORE_COMMIT_SEAM);
            transaction.commit().map_err(|error| classify_sqlite(&error))?;
            Ok(json!({"kind":"historyInvalidated","invalidated":true,"branchCoordinates":coordinates,
                      "visibleThroughSequence":own["visibleThroughSequence"],"historyVersion":own["historyVersion"]}))
        })
    }

    pub fn history_memory_sources(
        &self,
        identity: &Identity,
        workspace: &str,
        persona: &str,
        page: Option<HistoryPage>,
    ) -> Result<Value, StoreError> {
        let empty = || json!({"kind":"historyMemorySources","sources":[]});
        if workspace.is_empty() || persona.is_empty() {
            let head = self.current_history_head(identity)?;
            let authority =
                json!({"available":false,"deleted":head.is_none(),"currentBranchId":head});
            return Ok(match page {
                Some(_) => json!({"kind":"historyMemorySources","sources":[],"authority":authority,
                                  "nextBeforeSequence":null,"maxSources":MAX_SOURCES}),
                None => empty(),
            });
        }
        if let Some(page) = page {
            return self.paged_history_sources(identity, workspace, persona, page);
        }
        // On a root branch, the indexed sequence window can select original intents
        // without decoding unrelated provider, tool, and terminal envelopes.
        let inherited = self
            .branch_fork(&identity.session_id, &identity.branch_id)?
            .is_some();
        let history = if inherited {
            self.canonical_history_before(
                &identity.session_id,
                &identity.branch_id,
                HISTORY_WINDOW,
                None,
            )?
            .events
        } else {
            Vec::new()
        };
        let mut reader = self.reader()?;
        let snapshot = reader
            .transaction()
            .map_err(|error| classify_sqlite(&error))?;
        match Self::history_head(&snapshot, identity)? {
            None => {
                let _ = boundary(
                    &snapshot,
                    &identity.profile_id,
                    &identity.backend_id,
                    &identity.session_id,
                )?;
                return Ok(empty());
            }
            Some(head) if head != identity.branch_id => return Ok(empty()),
            _ => {}
        }
        let scope = proof_scope(&snapshot, identity, workspace, persona)?;
        let history = if inherited {
            history
        } else {
            let mut statement = snapshot.prepare(
                "SELECT envelope,row_digest,published_at FROM visible_history_events WHERE session_id=?1 \
                 AND branch_id=?2 AND category='user_intent' \
                 AND sequence>(SELECT MIN(COALESCE(MAX(sequence),0), ?4-1)-?3 FROM events \
                   WHERE session_id=?1 AND branch_id=?2 AND published_at IS NOT NULL) \
                 ORDER BY sequence",
            ).map_err(|error| classify_sqlite(&error))?;
            let rows = statement
                .query_map(
                    params![
                        identity.session_id,
                        identity.branch_id,
                        MAX_PAGE_EVENTS,
                        i64::MAX
                    ],
                    |row| {
                        Ok((
                            row.get::<_, String>(0)?,
                            row.get::<_, String>(1)?,
                            row.get::<_, String>(2)?,
                        ))
                    },
                )
                .map_err(|error| classify_sqlite(&error))?;
            rows.map(|row| {
                let (payload, digest, published) = row.map_err(|error| classify_sqlite(&error))?;
                recovery::decode_envelope(&payload, &digest, Some(&published))
            })
            .collect::<Result<Vec<_>, _>>()?
        };
        let mut exists = snapshot.prepare(
            "SELECT e.row_id,e.sequence FROM visible_history_events e LEFT JOIN retention_floors f \
             ON e.session_id=f.session_id AND e.branch_id=f.branch_id \
             WHERE e.event_id=?1 AND e.published_at IS NOT NULL AND e.sequence>COALESCE(f.floor_sequence,0)",
        ).map_err(|error| classify_sqlite(&error))?;
        let mut sources = Vec::new();
        for event in history.iter().rev() {
            if event.category != pet_kernel::Category::UserIntent
                || event.identity.profile_id != identity.profile_id
                || event.identity.backend_id != identity.backend_id
                || event.payload["workspaceId"].as_str() != Some(workspace)
                || event.payload["personaId"].as_str() != Some(persona)
                || event.payload["userTextVersion"].as_u64() != Some(1)
            {
                continue;
            }
            let position: Option<(i64, u64)> = exists
                .query_row(params![event.event_id], |row| {
                    Ok((row.get(0)?, row.get(1)?))
                })
                .optional()
                .map_err(|error| classify_sqlite(&error))?;
            let Some((_row_id, _sequence)) = position.filter(|(row, _)| scope.contains(*row))
            else {
                continue;
            };
            sources.push(
                json!({"eventId":event.event_id, "recordedAt":event.recorded_at,
                                "userTextRef":event.payload["userTextRef"]}),
            );
            if sources.len() == MAX_SOURCES {
                break;
            }
        }
        Ok(json!({"kind":"historyMemorySources","sources":sources}))
    }

    /// The paged read: candidates are gathered outside, but every fact that signs a source
    /// — the registered row, the branch and sequence, the refusal lookup, the bounded byte
    /// read, and any refusal write — is settled in one writer transaction.
    fn paged_history_sources(
        &self,
        identity: &Identity,
        workspace: &str,
        persona: &str,
        page: HistoryPage,
    ) -> Result<Value, StoreError> {
        let limit = page.limit.unwrap_or(MAX_SOURCES).min(MAX_SOURCES);
        let inherited = self
            .branch_fork(&identity.session_id, &identity.branch_id)?
            .is_some();
        let candidates: Vec<(String, u64)> = if inherited {
            let mut events = self
                .canonical_history_before(
                    &identity.session_id,
                    &identity.branch_id,
                    HISTORY_WINDOW,
                    page.before,
                )?
                .events;
            events.reverse();
            events
                .into_iter()
                .map(|event| (event.event_id, event.sequence))
                .collect()
        } else {
            let reader = self.reader()?;
            let before = page.before.unwrap_or(i64::MAX as u64).min(i64::MAX as u64) as i64;
            let mut statement = reader
                .prepare(
                    "SELECT event_id,sequence FROM visible_history_events WHERE session_id=?1 \
                 AND branch_id=?2 AND category='user_intent' AND sequence<?4 \
                 AND sequence>(SELECT MIN(COALESCE(MAX(sequence),0), ?4-1)-?3 FROM events \
                   WHERE session_id=?1 AND branch_id=?2 AND published_at IS NOT NULL) \
                 ORDER BY sequence",
                )
                .map_err(|error| classify_sqlite(&error))?;
            let rows = statement
                .query_map(
                    params![
                        identity.session_id,
                        identity.branch_id,
                        MAX_PAGE_EVENTS,
                        before
                    ],
                    |row| Ok((row.get::<_, String>(0)?, row.get::<_, u64>(1)?)),
                )
                .map_err(|error| classify_sqlite(&error))?;
            let mut candidates = rows
                .collect::<Result<Vec<_>, _>>()
                .map_err(|error| classify_sqlite(&error))?;
            candidates.reverse();
            candidates
        };
        let key = self.inner.history_proof_key;
        let store = self.clone();
        let read = PagedSourcesRead {
            scope: SourceReadScope {
                identity: identity.clone(),
                workspace: workspace.to_owned(),
                persona: persona.to_owned(),
            },
            limit,
            before: page.before,
            inherited,
            candidates,
        };
        self.inner.writer.run(move |connection| {
            let snapshot = connection
                .transaction()
                .map_err(|error| classify_sqlite(&error))?;
            let (reply, recorded) = paged_sources_in_transaction(&snapshot, &store, &key, &read)?;
            if recorded {
                crate::failpoint::hit(c4_revocation::C4_SOURCE_REVOCATION_BEFORE_COMMIT);
            }
            snapshot.commit().map_err(|error| classify_sqlite(&error))?;
            Ok(reply)
        })
    }

    /// One source by its event id, bounded to that one registered event.
    ///
    /// This is the deep-tail read: a client that holds an `eventId` does not need to know
    /// the record's sequence, and does not need to enumerate pages to reach it. Every fact
    /// that authorizes the row — session/branch lineage, publishing, the ordinary-history
    /// and fact-memory cutoffs, retention, workspace/persona scope, the refusal record and
    /// the original bytes — is read in one writer transaction, exactly as a page is.
    /// A coordinate the selected branch does not hold answers with an empty source list;
    /// it never falls back to another branch or to a wider read.
    pub fn history_memory_source(
        &self,
        identity: &Identity,
        workspace: &str,
        persona: &str,
        event_id: &str,
        candidate: Option<&Value>,
    ) -> Result<Value, StoreError> {
        let empty = |authority: Value| {
            json!({"kind":"historyMemorySources","sources":[],
            "authority":authority,"nextBeforeSequence":null,"maxSources":MAX_SOURCES})
        };
        if !pet_kernel::ids::is_namespaced_id(event_id) {
            return Err(StoreError::IllegalState(
                "invalid history source coordinate".into(),
            ));
        }
        if workspace.is_empty() || persona.is_empty() {
            let head = self.current_history_head(identity)?;
            let authority =
                json!({"available":false,"deleted":head.is_none(),"currentBranchId":head});
            return Ok(empty(authority));
        }
        let key = self.inner.history_proof_key;
        let store = self.clone();
        let read = PointSourceRead {
            scope: SourceReadScope {
                identity: identity.clone(),
                workspace: workspace.to_owned(),
                persona: persona.to_owned(),
            },
            event_id: event_id.to_owned(),
            candidate: candidate.cloned(),
        };
        self.inner.writer.run(move |connection| {
            let snapshot = connection
                .transaction()
                .map_err(|error| classify_sqlite(&error))?;
            let (reply, recorded) = point_source_in_transaction(&snapshot, &store, &key, &read)?;
            if recorded {
                crate::failpoint::hit(c4_revocation::C4_SOURCE_REVOCATION_BEFORE_COMMIT);
            }
            snapshot.commit().map_err(|error| classify_sqlite(&error))?;
            Ok(reply)
        })
    }
}

fn retention_floors(
    connection: &rusqlite::Connection,
    session_id: &str,
) -> Result<Vec<(String, i64)>, StoreError> {
    let mut rows = connection
        .prepare(
            "SELECT branch_id, floor_sequence FROM retention_floors \
         WHERE session_id=?1 ORDER BY branch_id",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let values = rows
        .query_map(params![session_id], |row| Ok((row.get(0)?, row.get(1)?)))
        .map_err(|error| classify_sqlite(&error))?;
    values
        .collect::<Result<Vec<_>, _>>()
        .map_err(|error| classify_sqlite(&error))
}

fn authority_snapshot(
    scope: &Scope<'_>,
    retention: &[(String, i64)],
    workspace: &str,
    persona: &str,
    rejected: Vec<Value>,
) -> Value {
    json!({"available":true,"historyFloor":scope.history_floor,
        "historyRevision":scope.history_revision,"forgetRevision":scope.fact_revision,
        "forgetThroughRow":scope.forget_floor,"retention":retention,"workspace":workspace,
        "persona":persona,"rejectedSources":rejected})
}

fn segment_reaches(
    connection: &rusqlite::Connection,
    session_id: &str,
    branch: &str,
    through: u64,
) -> Result<bool, StoreError> {
    if through == 0 {
        return Ok(true);
    }
    let through = i64::try_from(through)
        .map_err(|_| StoreError::IllegalState("fork cut is not addressable".into()))?;
    let high: Option<i64> = connection
        .query_row(
            "SELECT MAX(sequence) FROM events WHERE session_id=?1 AND branch_id=?2 \
         AND published_at IS NOT NULL AND sequence<=?3",
            params![session_id, branch, through],
            |row| row.get(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(high.is_some_and(|high| high >= through))
}

/// The lineage position of a record, or `None` when the selected branch does not hold it.
///
/// Canonical positions are `sum(preceding cuts) + local sequence`; a record above its
/// segment's cut, a cut the parent does not actually reach, or a segment that never
/// published through its own cut has no position. The walk is bounded by the lineage
/// itself (at most [`crate::branch::MAX_LINEAGE_DEPTH`] hops in a healthy store) and never
/// reads the history it positions.
fn canonical_position(
    connection: &rusqlite::Connection,
    session_id: &str,
    lineage: &[(String, u64)],
    branch: &str,
    sequence: u64,
) -> Result<Option<u64>, StoreError> {
    let mut offset = 0u64;
    for (member, through) in lineage.iter().rev() {
        if member == branch {
            if sequence > *through
                || (*through != i64::MAX as u64
                    && !segment_reaches(connection, session_id, member, *through)?)
            {
                return Ok(None);
            }
            return Ok(Some(offset.saturating_add(sequence)));
        }
        if *through == i64::MAX as u64 {
            break;
        }
        if !segment_reaches(connection, session_id, member, *through)? {
            return Ok(None);
        }
        offset = offset.saturating_add(*through);
    }
    Ok(None)
}

fn source_row(
    event_id: &str,
    recorded_at: &str,
    reference: &Value,
    position: u64,
    branch: &str,
    proof: String,
) -> Value {
    json!({
        "eventId": event_id,
        "recordedAt": recorded_at,
        "userTextRef": reference,
        "sequence": position,
        "sourceBranch": branch,
        "sourceProof": proof,
    })
}

/// The refusals one reply names back, bounded by [`MAX_REJECTED_SOURCES`].
///
/// The sources this page just examined come first: a client point-asking about one row must
/// always learn that row's refusal, even when the store holds more refusals than one reply
/// carries. The store-wide list then fills the remaining room, so a client that reads a head
/// page — which never touches an old row — still learns about it. Duplicates are reported
/// once, and both halves come from the same audit records.
fn rejection_list(
    connection: &rusqlite::Connection,
    identity: &Identity,
    examined: Vec<c4_revocation::Revoked>,
) -> Result<Vec<Value>, StoreError> {
    let mut seen = std::collections::BTreeSet::new();
    let mut listed: Vec<c4_revocation::Revoked> = Vec::new();
    for rejected in examined {
        if listed.len() == MAX_REJECTED_SOURCES {
            break;
        }
        if seen.insert(rejected.event_id.clone()) {
            listed.push(rejected);
        }
    }
    for rejected in c4_revocation::listed(connection, identity, MAX_REJECTED_SOURCES)? {
        if listed.len() == MAX_REJECTED_SOURCES {
            break;
        }
        if seen.insert(rejected.event_id.clone()) {
            listed.push(rejected);
        }
    }
    Ok(refusal_values(listed))
}

fn refusal_values(refusals: Vec<c4_revocation::Revoked>) -> Vec<Value> {
    refusals
        .into_iter()
        .map(|rejected| {
            json!({
                "eventId": rejected.event_id,
                "sequence": rejected.sequence,
                "branch": rejected.branch,
                "reason": c4_revocation::REASON,
            })
        })
        .collect()
}

/// One published history row as the store records it. Both the paged and the exact-id
/// read select the same seven columns and decode the envelope from them, so the shape
/// and its positional decode live here instead of in each query's closure.
struct RegisteredSource {
    event_id: String,
    sequence: u64,
    row_id: i64,
    branch: String,
    envelope: String,
    digest: String,
    published_at: Option<String>,
}

impl RegisteredSource {
    fn read(row: &rusqlite::Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            event_id: row.get(0)?,
            sequence: row.get(1)?,
            row_id: row.get(2)?,
            branch: row.get(3)?,
            envelope: row.get(4)?,
            digest: row.get(5)?,
            published_at: row.get(6)?,
        })
    }
}

/// Whose history one read is authorized against, in which workspace and persona. Both
/// transaction halves settle every fact against exactly this scope.
struct SourceReadScope {
    identity: Identity,
    workspace: String,
    persona: String,
}

/// One paged read: the scope, the page bounds, and the candidates gathered outside the
/// transaction. The in-transaction half takes this request rather than seven positions.
struct PagedSourcesRead {
    scope: SourceReadScope,
    limit: usize,
    before: Option<u64>,
    inherited: bool,
    candidates: Vec<(String, u64)>,
}

/// One exact-id read and the optional client-held candidate that may prove it.
struct PointSourceRead {
    scope: SourceReadScope,
    event_id: String,
    candidate: Option<Value>,
}

/// The paged read's authority half: everything here runs on the writer transaction, so
/// "the row is still registered", "the bytes still match", "this source is refused" and
/// the refusal write are one commit. A prune that commits first leaves no row (no
/// refusal is invented from the absence); a check that commits first leaves a refusal
/// that later prunes can find.
fn paged_sources_in_transaction(
    connection: &rusqlite::Connection,
    store: &Store,
    key: &[u8; 32],
    read: &PagedSourcesRead,
) -> Result<(Value, bool), StoreError> {
    let identity = &read.scope.identity;
    let workspace = read.scope.workspace.as_str();
    let persona = read.scope.persona.as_str();
    let candidates = read.candidates.as_slice();
    let empty = |authority: Value| {
        json!({"kind":"historyMemorySources","sources":[],"authority":authority,
               "nextBeforeSequence":null,"maxSources":MAX_SOURCES})
    };
    match Store::history_head(connection, identity)? {
        None => {
            let (floor, _) = boundary(
                connection,
                &identity.profile_id,
                &identity.backend_id,
                &identity.session_id,
            )?;
            return Ok((
                empty(json!({"available":false,"deleted":true,"historyFloor":floor})),
                false,
            ));
        }
        Some(head) if head != identity.branch_id => {
            return Ok((
                empty(json!({"available":false,"superseded":true,"currentBranchId":head})),
                false,
            ));
        }
        _ => {}
    }
    let scope = proof_scope(connection, identity, workspace, persona)?;
    let retention = retention_floors(connection, &identity.session_id)?;
    let lineage = proof_lineage(connection, identity, scope.declaration.is_some())?;
    let mut exists = connection.prepare(
        "SELECT e.event_id,e.sequence,e.row_id,e.branch_id,e.envelope,e.row_digest,e.published_at \
         FROM visible_history_events e LEFT JOIN retention_floors f \
         ON e.session_id=f.session_id AND e.branch_id=f.branch_id \
         WHERE e.event_id=?1 AND e.published_at IS NOT NULL AND e.sequence>COALESCE(f.floor_sequence,0)",
    ).map_err(|error| classify_sqlite(&error))?;
    let mut sources = Vec::new();
    let mut examined_refusals: Vec<c4_revocation::Revoked> = Vec::new();
    let mut next = None;
    let mut recorded = false;
    let mut read_budget = MAX_PAGE_READ_BYTES;
    // A page examines at most [`MAX_PAGE_EXAMINED`] candidates. Anything past that window
    // is left for the next page — the cursor already names the last candidate examined —
    // so reaching the window is a budget stop unless the page filled first.
    let mut stopped_for_budget = candidates.len() > MAX_PAGE_EXAMINED;
    for (candidate_event, candidate_sequence) in candidates.iter().take(MAX_PAGE_EXAMINED) {
        let previous_next = next;
        next = (*candidate_sequence > 1).then_some(*candidate_sequence);
        let registered = exists
            .query_row(params![candidate_event], RegisteredSource::read)
            .optional()
            .map_err(|error| classify_sqlite(&error))?;
        let Some(registered) = registered else {
            continue;
        };
        if registered.event_id != *candidate_event {
            continue;
        }
        // Canonical positions on an inherited segment are shifted by the lineage offsets;
        // the registered row still answers its own local sequence. Only the root branch's
        // candidate sequence is the registered sequence.
        if !read.inherited && registered.sequence != *candidate_sequence {
            continue;
        }
        if !scope.contains(registered.row_id) {
            continue;
        }
        if !lineage.iter().any(|(member, through)| {
            member == &registered.branch && registered.sequence <= *through
        }) {
            continue;
        }
        let Some(published) = registered.published_at else {
            continue;
        };
        let Ok(event) =
            recovery::decode_envelope(&registered.envelope, &registered.digest, Some(&published))
        else {
            continue;
        };
        if event.category != pet_kernel::Category::UserIntent
            || event.event_id != registered.event_id
            || event.identity.session_id != identity.session_id
            || event.identity.profile_id != identity.profile_id
            || event.identity.backend_id != identity.backend_id
            || event.identity.branch_id != registered.branch
            || event.payload["workspaceId"].as_str() != Some(workspace)
            || event.payload["personaId"].as_str() != Some(persona)
            || event.payload["userTextVersion"].as_u64() != Some(1)
        {
            continue;
        }
        let reference = &event.payload["userTextRef"];
        let Some(original) = reference["digest"].as_str() else {
            continue;
        };
        // A row already refused is never signed again, even if its bytes were repaired.
        if c4_revocation::revoked(connection, &identity.profile_id, registered.row_id)? {
            examined_refusals.push(c4_revocation::Revoked {
                event_id: registered.event_id.clone(),
                sequence: registered.sequence,
                branch: registered.branch.clone(),
            });
            continue;
        }
        // Charge the full possible read before it happens. If the page cannot afford it,
        // this candidate stays unprocessed and the cursor stays at the last processed row;
        // the next page (`sequence < next`) starts with it.
        let charge = reference["totalBytes"]
            .as_u64()
            .filter(|size| (1..=history_proof::MAX_ORIGINAL_BYTES).contains(size))
            .map(|size| size + 1)
            .unwrap_or(0);
        if charge > read_budget {
            next = previous_next;
            stopped_for_budget = true;
            break;
        }
        read_budget -= charge;
        match history_proof::read_excerpt(store.blobs(), reference) {
            ExcerptRead::Verified(excerpt) => {
                let proof = {
                    let source = Source {
                        event: &event.event_id,
                        branch: &registered.branch,
                        row_id: registered.row_id,
                        sequence: registered.sequence,
                        original,
                    };
                    scope.sign(key, &source, &excerpt)
                };
                sources.push(source_row(
                    &event.event_id,
                    &event.recorded_at,
                    reference,
                    *candidate_sequence,
                    &registered.branch,
                    proof,
                ));
            }
            ExcerptRead::Mismatch => {
                c4_revocation::record(
                    connection,
                    identity,
                    registered.row_id,
                    &event.event_id,
                    registered.sequence,
                    &registered.branch,
                )?;
                recorded = true;
            }
            // Not byte evidence: the row is withheld, but nothing permanent is written.
            ExcerptRead::Unavailable | ExcerptRead::Unusable => {}
        }
        if sources.len() == read.limit {
            // Filled the page before the examined window ran out: the bound did not stop us.
            stopped_for_budget = false;
            break;
        }
    }
    if !stopped_for_budget && !read.inherited && sources.len() < read.limit {
        let high: i64 = connection
            .query_row(
                "SELECT COALESCE(MAX(sequence),0) FROM events \
            WHERE session_id=?1 AND branch_id=?2 AND published_at IS NOT NULL",
                params![identity.session_id, identity.branch_id],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        let before_position = read.before.unwrap_or(i64::MAX as u64).min(i64::MAX as u64) as i64;
        let scan_from = high
            .min(before_position - 1)
            .saturating_sub(MAX_PAGE_EVENTS as i64)
            + 1;
        next = (scan_from > 1).then_some(scan_from as u64);
    }
    // The refusal facts are read after this transaction has done its own work, so a page
    // that just proved a source wrong names it in the same reply that withholds it.
    let rejected = rejection_list(connection, identity, examined_refusals)?;
    let authority = authority_snapshot(&scope, &retention, workspace, persona, rejected);
    Ok((
        json!({"kind":"historyMemorySources","sources":sources,"authority":authority,
               "nextBeforeSequence":next,"maxSources":MAX_SOURCES}),
        recorded,
    ))
}

/// The exact-id half of [`Store::history_memory_source`], on one writer transaction.
///
fn point_authority_snapshot(
    scope: &Scope<'_>,
    retention: &[(String, i64)],
    rejected: Vec<Value>,
    event_id: &str,
    status: Option<&str>,
) -> Value {
    let mut authority =
        authority_snapshot(scope, retention, scope.workspace, scope.persona, rejected);
    if let Some(status) = status {
        authority["sourceRefusalCheck"] = json!({"eventId": event_id, "status": status});
    }
    authority
}

/// Reads the named source and any durable refusal in the same writer transaction.
fn point_source_in_transaction(
    connection: &rusqlite::Connection,
    store: &Store,
    key: &[u8; 32],
    read: &PointSourceRead,
) -> Result<(Value, bool), StoreError> {
    let identity = &read.scope.identity;
    let workspace = read.scope.workspace.as_str();
    let persona = read.scope.persona.as_str();
    let event_id = read.event_id.as_str();
    let candidate = read.candidate.as_ref();
    let empty = |authority: Value| {
        json!({"kind":"historyMemorySources","sources":[],"authority":authority,
               "nextBeforeSequence":null,"maxSources":MAX_SOURCES})
    };
    match Store::history_head(connection, identity)? {
        None => {
            let (floor, _) = boundary(
                connection,
                &identity.profile_id,
                &identity.backend_id,
                &identity.session_id,
            )?;
            return Ok((
                empty(json!({"available":false,"deleted":true,"historyFloor":floor})),
                false,
            ));
        }
        Some(head) if head != identity.branch_id => {
            return Ok((
                empty(json!({"available":false,"superseded":true,
                                    "currentBranchId":head})),
                false,
            ));
        }
        _ => {}
    }
    let scope = proof_scope(connection, identity, workspace, persona)?;
    let retention = retention_floors(connection, &identity.session_id)?;
    let lineage = proof_lineage(connection, identity, scope.declaration.is_some())?;
    let mut checked_candidate = None;
    if let Some(candidate) = candidate.filter(|candidate| {
        candidate["sourceProof"].is_string()
            && candidate["text"].is_string()
            && candidate["sequence"].is_u64()
            && candidate["sourceBranch"].is_string()
    }) {
        let text = candidate["text"].as_str().unwrap_or_default();
        let source_branch = candidate["sourceBranch"].as_str().unwrap_or_default();
        let source_sequence = candidate["sequence"].as_u64().unwrap_or_default();
        let proof = candidate["sourceProof"].as_str().unwrap_or_default();
        if !text.is_empty() && text.len() <= 387 && proof.len() <= 180 {
            if let Some((claims, tag)) = history_proof::unpack(proof, event_id, source_branch) {
                if scope.verifies(key, &claims, text, &tag)
                    && canonical_position(
                        connection,
                        &identity.session_id,
                        &lineage,
                        source_branch,
                        claims.sequence,
                    )? == Some(source_sequence)
                {
                    if c4_revocation::revoked(connection, &identity.profile_id, claims.row_id)? {
                        let rejected = rejection_list(
                            connection,
                            identity,
                            vec![c4_revocation::Revoked {
                                event_id: event_id.to_owned(),
                                sequence: source_sequence,
                                branch: source_branch.to_owned(),
                            }],
                        )?;
                        return Ok((
                            empty(point_authority_snapshot(
                                &scope,
                                &retention,
                                rejected,
                                event_id,
                                Some("refused"),
                            )),
                            false,
                        ));
                    }
                    checked_candidate = Some((claims.row_id, source_sequence));
                }
            }
        }
    }
    let mut exists = connection.prepare(
        "SELECT e.event_id,e.sequence,e.row_id,e.branch_id,e.envelope,e.row_digest,e.published_at \
         FROM visible_history_events e LEFT JOIN retention_floors f \
         ON e.session_id=f.session_id AND e.branch_id=f.branch_id \
         WHERE e.event_id=?1 AND e.session_id=?2 AND e.published_at IS NOT NULL \
           AND e.sequence>COALESCE(f.floor_sequence,0)",
    ).map_err(|error| classify_sqlite(&error))?;
    let registered = exists
        .query_row(
            params![event_id, identity.session_id],
            RegisteredSource::read,
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let candidate_status = candidate.map(|_| match checked_candidate {
        Some(_) => "clear",
        None => "unknown",
    });
    let withheld = |examined_refusals: Vec<c4_revocation::Revoked>,
                    status: Option<&str>|
     -> Result<Value, StoreError> {
        let rejected = rejection_list(connection, identity, examined_refusals)?;
        Ok(empty(point_authority_snapshot(
            &scope, &retention, rejected, event_id, status,
        )))
    };
    let Some(registered) = registered else {
        let refusal = c4_revocation::exact(connection, &scope, &lineage, event_id)?;
        return Ok((
            withheld(refusal.into_iter().collect(), candidate_status)?,
            false,
        ));
    };
    let refused = || {
        let (position, status) = match checked_candidate {
            Some((checked_row, position)) if checked_row == registered.row_id => {
                (position, Some("refused"))
            }
            _ => (registered.sequence, candidate_status),
        };
        withheld(
            vec![c4_revocation::Revoked {
                event_id: registered.event_id.clone(),
                sequence: position,
                branch: registered.branch.clone(),
            }],
            status,
        )
    };
    let Some(published) = registered.published_at else {
        return Ok((withheld(Vec::new(), candidate_status)?, false));
    };
    if !scope.contains(registered.row_id)
        || !lineage.iter().any(|(member, through)| {
            member == &registered.branch && registered.sequence <= *through
        })
    {
        return Ok((withheld(Vec::new(), candidate_status)?, false));
    }
    let Ok(event) =
        recovery::decode_envelope(&registered.envelope, &registered.digest, Some(&published))
    else {
        return Ok((withheld(Vec::new(), candidate_status)?, false));
    };
    if event.event_id != registered.event_id
        || event.sequence != registered.sequence
        || event.category != pet_kernel::Category::UserIntent
        || event.identity.session_id != identity.session_id
        || event.identity.profile_id != identity.profile_id
        || event.identity.backend_id != identity.backend_id
        || event.identity.branch_id != registered.branch
        || event.payload["workspaceId"].as_str() != Some(workspace)
        || event.payload["personaId"].as_str() != Some(persona)
        || event.payload["userTextVersion"].as_u64() != Some(1)
    {
        return Ok((withheld(Vec::new(), candidate_status)?, false));
    }
    // A row already refused is never signed again, even if its bytes were repaired.
    if c4_revocation::revoked(connection, &identity.profile_id, registered.row_id)? {
        return Ok((refused()?, false));
    }
    let reference = &event.payload["userTextRef"];
    let Some(original) = reference["digest"].as_str() else {
        return Ok((withheld(Vec::new(), candidate_status)?, false));
    };
    match history_proof::read_excerpt(store.blobs(), reference) {
        ExcerptRead::Verified(excerpt) => {
            let Some(position) = canonical_position(
                connection,
                &identity.session_id,
                &lineage,
                &registered.branch,
                registered.sequence,
            )?
            else {
                return Ok((withheld(Vec::new(), candidate_status)?, false));
            };
            let proof = {
                let source = Source {
                    event: &event.event_id,
                    branch: &registered.branch,
                    row_id: registered.row_id,
                    sequence: registered.sequence,
                    original,
                };
                scope.sign(key, &source, &excerpt)
            };
            let source = source_row(
                &event.event_id,
                &event.recorded_at,
                reference,
                position,
                &registered.branch,
                proof,
            );
            let rejected = rejection_list(connection, identity, Vec::new())?;
            Ok((
                json!({"kind":"historyMemorySources","sources":[source],
                       "authority":point_authority_snapshot(&scope, &retention, rejected,
                                                       registered.event_id.as_str(), candidate_status),
                       "nextBeforeSequence":null,"maxSources":MAX_SOURCES}),
                false,
            ))
        }
        ExcerptRead::Mismatch => {
            c4_revocation::record(
                connection,
                identity,
                registered.row_id,
                &event.event_id,
                registered.sequence,
                &registered.branch,
            )?;
            Ok((refused()?, true))
        }
        // Not byte evidence: the row is withheld, but nothing permanent is written.
        ExcerptRead::Unavailable | ExcerptRead::Unusable => {
            Ok((withheld(Vec::new(), candidate_status)?, false))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::c4_revocation;
    use rusqlite::Connection;

    fn db() -> Connection {
        let db = Connection::open_in_memory().expect("memory db");
        db.execute_batch(
            "CREATE TABLE recovery_audit (
                 audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                 at TEXT NOT NULL,
                 kind TEXT NOT NULL,
                 detail TEXT NOT NULL
             );",
        )
        .expect("audit table");
        db.execute_batch(crate::schema::C4_SOURCE_REVOCATION_SCHEMA_SQL)
            .expect("revocation index");
        db
    }

    fn identity() -> Identity {
        Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:main",
        )
    }

    fn refusal(event: &str, sequence: u64) -> c4_revocation::Revoked {
        c4_revocation::Revoked {
            event_id: event.to_string(),
            sequence,
            branch: "branch:main".to_string(),
        }
    }

    #[test]
    fn a_page_scoped_refusal_is_named_ahead_of_the_store_wide_cap() {
        let db = db();
        let identity = identity();
        for row in 1..=MAX_REJECTED_SOURCES as i64 {
            c4_revocation::record(
                &db,
                &identity,
                row,
                &format!("event:listed-{row}"),
                row as u64,
                "branch:main",
            )
            .expect("record");
        }
        // The 65th refusal is outside one reply's store-wide window.
        c4_revocation::record(&db, &identity, 65, "event:examined", 65, "branch:main")
            .expect("record");
        let listed =
            rejection_list(&db, &identity, vec![refusal("event:examined", 65)]).expect("listing");
        assert_eq!(
            listed.len(),
            MAX_REJECTED_SOURCES,
            "one reply stays bounded"
        );
        assert_eq!(
            listed[0]["eventId"], "event:examined",
            "the examined source is always named"
        );
        assert_eq!(listed[0]["reason"], c4_revocation::REASON);
        assert_eq!(listed[0]["sequence"], 65);
        assert_eq!(listed[0]["branch"], "branch:main");
    }

    #[test]
    fn a_refusal_that_is_both_examined_and_listed_is_named_once() {
        let db = db();
        let identity = identity();
        for row in 1..=MAX_REJECTED_SOURCES as i64 {
            c4_revocation::record(
                &db,
                &identity,
                row,
                &format!("event:listed-{row}"),
                row as u64,
                "branch:main",
            )
            .expect("record");
        }
        let listed =
            rejection_list(&db, &identity, vec![refusal("event:listed-1", 1)]).expect("listing");
        assert_eq!(listed.len(), MAX_REJECTED_SOURCES);
        assert_eq!(
            listed
                .iter()
                .filter(|item| item["eventId"] == "event:listed-1")
                .count(),
            1,
            "one source, one entry"
        );
    }
}
