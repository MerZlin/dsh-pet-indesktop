use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::VersionState;
use pet_kernel::ports::{
    RewindCommit, RewindPort, TargetObservation, ToolExecution, REWIND_COMMITS_KEY,
};
use pet_kernel::Identity;
use pet_store::Store;
use serde_json::{json, Value};
use std::io::Read;

pub struct RewindService(pub Store);

/// What `rewind.read` may say about one turn (ipc-v1 `rewind.read`).
///
/// Six answers, each with positive evidence behind it, and none of them may be
/// folded into another:
///
/// * [`READY`] — a trusted `after` exists for at least one path. A partly
///   restorable turn is still `ready`: the entries that cannot be restored carry
///   their own `unverified` status instead of disappearing.
/// * [`IN_PROGRESS`] — the source turn has no durable terminal yet.
/// * [`NO_EFFECT`] — the ledger proves nothing was published (no row ever crossed
///   the execute barrier).
/// * [`UNCERTAIN`] — a write crossed the barrier and left no trusted credential.
///   Seeing the old bytes afterwards is *not* evidence that nothing was written.
/// * [`EXPIRED`] — this turn's copies are past the retention window (or were
///   already reclaimed). `entries` is empty; this never means "nothing was changed".
/// * [`NO_RECORD`] — there is no rewind record for this turn at all.
pub struct Availability {
    pub availability: &'static str,
    pub entries: Vec<Value>,
}

/// A trusted `after` exists for at least one path.
pub const READY: &str = "ready";
/// The source turn has no durable terminal yet.
pub const IN_PROGRESS: &str = "in_progress";
/// The ledger proves the write never reached the publish point.
pub const NO_EFFECT: &str = "no_effect";
/// A write may have reached the file system without leaving a credential.
pub const UNCERTAIN: &str = "uncertain";
/// The copies are past the retention window; the files were not changed by undo.
pub const EXPIRED: &str = "expired";
/// No rewind record exists for this turn.
pub const NO_RECORD: &str = "no_record";

/// Records one path's `after` credential durably, before the tool has returned.
///
/// §2 of the L2 spec: a multi-file merge settles **per file**, not per batch. A batch that
/// dies on its third file must still be undoable for the first two, and one `settle` after
/// the tool returns cannot do that — until it runs, those credentials exist only in this
/// process's memory, which is exactly what a kill takes away.
///
/// The document is selected by `(operation_id, target path)`: a caller holding an operation id
/// may only update that operation's own document, even when another operation in the same turn
/// prepared the same path. The whole document is preserved with only the matching entry's
/// `after` updated. A missing operation document or a path absent from the selected document is
/// an explicit error; silently succeeding would leave a published file without a credential.
/// The operation-id-less legacy call form still resolves a unique document that prepared the
/// path, and a turn with no prepared documents at all remains a no-op for direct service
/// callers / loops without a rewind port that never entered the rewind prepare step. Once any
/// document exists for the turn, a missing operation document or missing target is an error.
///
/// Idempotent by construction: the same path gets the same `after`.
pub fn record_after_path(
    store: &Store,
    identity: &Identity,
    turn: &str,
    path: &str,
    digest: Option<String>,
) -> Result<(), String> {
    let documents = store
        .rewind_read(identity, turn)
        .map_err(|error| error.to_string())?;
    let caller_operation = identity.operation_id.clone();
    if documents.is_empty() {
        // No rewind ledger was prepared for this turn at all (a direct service caller or a
        // loop without a rewind port): there is no document to keep in sync.
        return Ok(());
    }
    let (selected, selected_operation) =
        select_document(&documents, caller_operation.as_deref(), turn, path, true)?.ok_or_else(
            || format!("the rewind target {path} is not in any prepared document for {turn}"),
        )?;
    let mut document = documents
        .into_iter()
        .nth(selected)
        .ok_or_else(|| format!("the rewind document for {selected_operation} vanished"))?;
    let Some(entries) = document["entries"].as_array_mut() else {
        return Err(format!(
            "the rewind document for {selected_operation} has no entries array"
        ));
    };
    let mut touched = false;
    for entry in entries.iter_mut() {
        if entry["target"]["normalized"].as_str() == Some(path) {
            entry["after"] = json!({
                "state": if digest.is_some() { "file" } else { "absent" },
                "digest": digest,
            });
            touched = true;
        }
    }
    if !touched {
        return Err(format!(
            "the rewind target {path} is not prepared in the rewind document for {selected_operation}"
        ));
    }
    let mut row = identity.clone();
    row.operation_id = Some(selected_operation);
    store
        .rewind_save(row, document, false)
        .map_err(|error| error.to_string())
}

/// Withdraws one path's durable `after` credential, returning its prepared entry to the state
/// before the publish recorded it.
///
/// A rollback that puts a file back at its pre-merge bytes must not leave a persisted `after`
/// for bytes the merge no longer owns: a process that exits before `settle` would otherwise
/// read the ledger as a committed credential for a version that is not on disk. The document is
/// selected by the same `(operation_id, path)` rule as [`record_after_path`]; a missing document
/// or path means there is no credential to withdraw, and an entry that never recorded an
/// `after` is left untouched without a write.
pub fn withdraw_after_path(
    store: &Store,
    identity: &Identity,
    turn: &str,
    path: &str,
) -> Result<(), String> {
    let documents = store
        .rewind_read(identity, turn)
        .map_err(|error| error.to_string())?;
    if documents.is_empty() {
        return Ok(());
    }
    let caller_operation = identity.operation_id.clone();
    let Some((selected, selected_operation)) =
        select_document(&documents, caller_operation.as_deref(), turn, path, false)?
    else {
        return Ok(());
    };
    let mut document = documents
        .into_iter()
        .nth(selected)
        .ok_or_else(|| format!("the rewind document for {selected_operation} vanished"))?;
    let Some(entries) = document["entries"].as_array_mut() else {
        return Ok(());
    };
    let mut touched = false;
    for entry in entries.iter_mut() {
        if entry["target"]["normalized"].as_str() == Some(path) {
            if let Some(object) = entry.as_object_mut() {
                if object.remove("after").is_some() {
                    touched = true;
                }
            }
        }
    }
    if !touched {
        return Ok(());
    }
    let mut row = identity.clone();
    row.operation_id = Some(selected_operation);
    store
        .rewind_save(row, document, false)
        .map_err(|error| error.to_string())
}

fn select_document(
    documents: &[Value],
    caller_operation: Option<&str>,
    turn: &str,
    path: &str,
    strict: bool,
) -> Result<Option<(usize, String)>, String> {
    let operation_of = |document: &Value| -> Option<String> {
        document
            .get("identity")
            .and_then(|identity| identity.get("operationId"))
            .and_then(Value::as_str)
            .map(str::to_string)
    };
    let has_path = |document: &Value| -> bool {
        document
            .get("entries")
            .and_then(Value::as_array)
            .is_some_and(|entries| {
                entries
                    .iter()
                    .any(|entry| entry["target"]["normalized"].as_str() == Some(path))
            })
    };
    if let Some(operation) = caller_operation {
        return match documents
            .iter()
            .position(|document| operation_of(document).as_deref() == Some(operation))
        {
            Some(index) => Ok(Some((index, operation.to_string()))),
            None if strict => Err(format!(
                "the rewind operation {operation} has no prepared document for {turn}"
            )),
            None => Ok(None),
        };
    }
    let matching: Vec<(usize, String)> = documents
        .iter()
        .enumerate()
        .filter_map(|(index, document)| {
            if !has_path(document) {
                return None;
            }
            operation_of(document).map(|operation| (index, operation))
        })
        .collect();
    match matching.as_slice() {
        [] if strict => Err(format!(
            "the rewind target {path} is not in any prepared document for {turn}"
        )),
        [] => Ok(None),
        [(index, operation)] => Ok(Some((*index, operation.clone()))),
        many => Err(format!(
            "the rewind target {path} is prepared by {} operations in {turn} ({}); record it with its operationId",
            many.len(),
            many.iter()
                .map(|(_, operation)| operation.as_str())
                .collect::<Vec<_>>()
                .join(", ")
        )),
    }
}

impl RewindService {
    /// The expanded ledger for one turn, folded by path.
    pub fn entries(&self, identity: &Identity, turn: &str) -> Result<Vec<Value>, String> {
        Self::fold(self.read(identity, turn)?)
    }

    /// The verdict `rewind.read` carries, at the wall clock.
    pub fn availability(&self, identity: &Identity, turn: &str) -> Result<Availability, String> {
        self.availability_at(identity, turn, pet_kernel::time::now_epoch_millis())
    }

    /// The same verdict with an injected clock.
    ///
    /// Expiry is a *read-time* predicate as well as a cleanup step: a copy that is
    /// past the window is already unusable even when nothing has physically removed
    /// it yet, and answering `ready` there would offer an undo that cannot work.
    pub fn availability_at(
        &self,
        identity: &Identity,
        turn: &str,
        now_millis: u128,
    ) -> Result<Availability, String> {
        let facts = self
            .0
            .rewind_facts(identity, turn)
            .map_err(|error| error.to_string())?;
        if facts.reclaimed_at.is_some() {
            return Ok(Availability {
                availability: EXPIRED,
                entries: Vec::new(),
            });
        }
        if facts.rows.is_empty() {
            return Ok(Availability {
                availability: NO_RECORD,
                entries: Vec::new(),
            });
        }
        let entries = Self::fold(
            facts
                .rows
                .iter()
                .map(|row| row.document.clone())
                .collect::<Vec<_>>(),
        )?;
        if !facts.turn_found || facts.terminal_state.is_none() {
            // The turn is not over: there is nothing to settle yet, and hiding the
            // rows to look like "nothing happened" is not an answer.
            return Ok(Availability {
                availability: IN_PROGRESS,
                entries,
            });
        }
        let window = self
            .0
            .retention_policy()
            .map(|policy| policy.max_age_seconds as u128 * 1000);
        if window.is_some_and(|window| {
            facts
                .eligible_at()
                .is_some_and(|eligible_at| now_millis >= eligible_at + window)
        }) {
            return Ok(Availability {
                availability: EXPIRED,
                entries: Vec::new(),
            });
        }
        if entries.iter().any(|entry| entry["status"] == "committed") {
            return Ok(Availability {
                availability: READY,
                entries,
            });
        }
        if facts.may_have_published() || facts.settled_without_credential() {
            return Ok(Availability {
                availability: UNCERTAIN,
                entries,
            });
        }
        if facts.proven_unpublished() {
            let entries = entries
                .into_iter()
                .map(|mut entry| {
                    entry["status"] = json!("not_applied");
                    entry
                })
                .collect();
            return Ok(Availability {
                availability: NO_EFFECT,
                entries,
            });
        }
        // Nothing above could prove anything about this turn: say so rather than
        // choosing the comfortable answer.
        Ok(Availability {
            availability: UNCERTAIN,
            entries,
        })
    }

    fn fold(rows: Vec<Value>) -> Result<Vec<Value>, String> {
        let mut entries = std::collections::BTreeMap::<String, Value>::new();
        for row in rows {
            for entry in row["entries"].as_array().into_iter().flatten() {
                let path = entry["target"]["normalized"]
                    .as_str()
                    .ok_or("rewind path missing")?
                    .to_string();
                if row["status"] == "not_started" {
                    continue;
                }
                let merged = entries.entry(path).or_insert_with(|| entry.clone());
                // A later write cannot establish what an earlier unknown effect changed.
                if merged["status"] == "unverified" {
                    continue;
                }
                if entry.get("after").is_some() {
                    merged["after"] = entry["after"].clone();
                    merged["status"] = json!("committed");
                } else {
                    merged
                        .as_object_mut()
                        .ok_or("invalid rewind entry")?
                        .remove("after");
                    merged["status"] = json!("unverified");
                }
            }
        }
        Ok(entries.into_values().collect())
    }

    pub fn restore_tool(
        &self,
        identity: &Identity,
        turn: &str,
        paths: Option<&[String]>,
    ) -> Result<pet_tools::rewind::RewindRestore, String> {
        // A copy past its window is not restorable even if the rows and bytes are
        // still on disk: the window is the promise, and promising more because the
        // cleanup has not run yet would break it right after the first pass does.
        if self.availability(identity, turn)?.availability == EXPIRED {
            return Err("rewind_expired".into());
        }
        let mut files = std::collections::BTreeMap::new();
        for entry in self.entries(identity, turn)? {
            let path = entry["target"]["normalized"]
                .as_str()
                .ok_or("rewind path missing")?
                .to_string();
            if paths.is_some_and(|paths| !paths.contains(&path)) {
                continue;
            }
            if entry.get("after").is_none() {
                continue;
            }
            let before = if entry["before"].is_null() {
                None
            } else {
                let digest = entry["before"]["digest"]
                    .as_str()
                    .ok_or("rewind blob digest missing")?;
                Some(
                    match self
                        .0
                        .read_referenced_blob(&identity.profile_id, digest)
                        .map_err(|error| error.to_string())?
                    {
                        pet_store::ReferencedBlob::Bytes(bytes) => bytes,
                        pet_store::ReferencedBlob::Unreferenced => {
                            return Err("rewind copy expired".into());
                        }
                    },
                )
            };
            files.insert(
                path,
                pet_tools::rewind::RestoreFile {
                    before,
                    after: entry["after"]["digest"].as_str().map(str::to_string),
                },
            );
        }
        Ok(pet_tools::rewind::RewindRestore(files))
    }

    pub fn read(&self, identity: &Identity, turn: &str) -> Result<Vec<Value>, String> {
        self.0
            .rewind_read(identity, turn)
            .map_err(|error| error.to_string())
    }
}

impl RewindPort for RewindService {
    fn prepare(&self, identity: &Identity, targets: &[TargetObservation]) -> Result<Value, String> {
        let mut entries = Vec::new();
        let mut blobs = Vec::new();
        let mut total_bytes = 0usize;
        for target in targets {
            let before = match target.version_state {
                VersionState::Absent => {
                    match std::fs::symlink_metadata(&target.normalized) {
                        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                        _ => return Err(format!("rewind target appeared: {}", target.normalized)),
                    }
                    None
                }
                VersionState::Present => {
                    let file = std::fs::File::open(&target.normalized)
                        .map_err(|error| error.to_string())?;
                    if !file
                        .metadata()
                        .map_err(|error| error.to_string())?
                        .is_file()
                    {
                        return Err("rewind target is not a regular file".into());
                    }
                    let mut bytes = Vec::new();
                    file.take(64 * 1024 * 1024 + 1)
                        .read_to_end(&mut bytes)
                        .map_err(|error| error.to_string())?;
                    if bytes.len() > 64 * 1024 * 1024 {
                        return Err("rewind pre-image exceeds 64 MiB".into());
                    }
                    total_bytes += bytes.len();
                    if total_bytes > 256 * 1024 * 1024 {
                        return Err("rewind operation exceeds 256 MiB".into());
                    }
                    if target.version.as_deref() != Some(sha256_digest(&bytes).as_str()) {
                        return Err(format!("rewind target changed: {}", target.normalized));
                    }
                    let reference = pet_kernel::BlobRef::from_digest(
                        &sha256_digest(&bytes),
                        bytes.len() as u64,
                        None,
                    );
                    blobs.push(bytes);
                    Some(reference)
                }
                _ => return Err(format!("rewind target unreadable: {}", target.normalized)),
            };
            entries.push(json!({"target": target, "before": before}));
        }
        let document = json!({"identity": identity, "status": "prepared", "entries": entries});
        self.0
            .rewind_prepare(identity.clone(), document.clone(), blobs)
            .map_err(|error| error.to_string())?;
        Ok(document)
    }

    fn settle(
        &self,
        identity: &Identity,
        mut prepared: Value,
        execution: &ToolExecution,
    ) -> Result<(), String> {
        let commits: Vec<RewindCommit> = execution
            .details
            .as_ref()
            .and_then(|details| details.get(REWIND_COMMITS_KEY))
            .cloned()
            .map(serde_json::from_value)
            .transpose()
            .map_err(|error| error.to_string())?
            .unwrap_or_default();
        prepared["status"] = json!(if !execution.side_effect_started {
            "not_started"
        } else {
            "settled"
        });
        prepared["outcome"] =
            serde_json::to_value(execution.outcome).map_err(|error| error.to_string())?;
        if let Some(entries) = prepared["entries"].as_array_mut() {
            for entry in entries {
                let path = entry["target"]["normalized"].as_str().unwrap_or_default();
                if let Some(commit) = commits.iter().find(|commit| commit.path == path) {
                    entry["after"] = json!({"state": if commit.digest.is_some() { "file" } else { "absent" }, "digest": commit.digest});
                } else if execution.side_effect_started {
                    entry["status"] = json!("unverified");
                }
            }
        }
        self.0
            .rewind_save(identity.clone(), prepared, false)
            .map_err(|error| error.to_string())
    }
}
