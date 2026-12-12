//! The memory service: the one owner of "what may the assistant remember".
//!
//! ## Why a service and not a file per role
//!
//! Before this module each role had its own `memory.json` under its session
//! directory. Two consequences, both wrong:
//!
//! * **Nothing was shared.** A preference the user stated to one pet was invisible to
//!   the assistant, and a project rule learned in the harness was invisible to the
//!   chat window — the same user, told three times, remembered zero times.
//! * **The file was the authority.** Two writers (chat window, settings process) raced
//!   over one JSON through an advisory lock, so "remember this" could lose to "clear
//!   all" and nobody could say which write won.
//!
//! So memory became a fact domain of its own in `pet-store` (three tables, one writer,
//! one transaction per mutation — see `pet_store::memory`) and this service is its
//! only surface. Chat windows, personas, the harness and headless are all clients of
//! the same writer.
//!
//! ## What it is not
//!
//! * **Not a turn.** Remembering something is a memory mutation, never a fabricated
//!   user message in the event log.
//! * **Not retention-scoped.** Memory outlives the events it was learned from; pruning
//!   last month's turns is not a reason to forget what the user said.
//! * **Not an authorization store.** Permission, approval, budget and tool availability
//!   live in the execution policy (`config_service`, `pet-permission`). The memory
//!   gates refuse a line that claims one, and there is no field it could be stored in.
//! * **Not a scope negotiator.** The user profile is the store's own profile id; the
//!   caller cannot name somebody else's. Workspace / persona / session scope ids are
//!   supplied by the host that owns those identities, and a query that names none of
//!   them sees no rows from those scopes rather than all of them.

use serde_json::{json, Value};

use pet_kernel::memory::FileObservation;
use pet_store::memory::{
    MemoryCursor, MemoryDraft, MemoryEntry, MemoryImportBatch, MemoryImportDiagnostic,
    MemoryImportEntry, MemoryImportOutcome, MemoryKind, MemoryMutation, MemoryMutationOutcome,
    MemoryOperation, MemoryOrigin, MemoryQuery, MemoryScope, SourceRef,
};
use pet_store::Store;

/// What can go wrong before or during a memory call.
///
/// Two shapes only, because the caller's decision is binary: "you sent something I
/// cannot interpret" (`-32602`) versus "the authority failed" (an internal fault).
/// A refusal that the *service decided* is not an error at all — it is the answer
/// (`outcome: "refused"`), so a client never has to parse a message to find out that
/// the credential gate fired.
#[derive(Debug)]
pub enum MemoryError {
    InvalidParams(String),
    Store(pet_store::StoreError),
}

impl std::fmt::Display for MemoryError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            MemoryError::InvalidParams(message) => write!(formatter, "{message}"),
            MemoryError::Store(error) => write!(formatter, "memory store failed: {error}"),
        }
    }
}

impl std::error::Error for MemoryError {}

/// One handle per request; it reads nothing until asked and owns no state.
#[derive(Clone)]
pub struct MemoryService {
    store: Store,
}

impl MemoryService {
    pub fn new(store: Store) -> MemoryService {
        MemoryService { store }
    }

    /// The shared user profile: the store's own profile id, never a caller's string.
    fn user_profile_id(&self) -> String {
        self.store.profile_id().to_string()
    }

    fn value_error(message: impl Into<String>) -> MemoryError {
        MemoryError::InvalidParams(message.into())
    }

    fn bad_field(name: &str, expected: &str) -> MemoryError {
        MemoryError::InvalidParams(format!("{name} must be {expected}"))
    }

    fn text(params: &Value, name: &str) -> Result<String, MemoryError> {
        params
            .get(name)
            .and_then(Value::as_str)
            .map(|value| value.to_string())
            .ok_or_else(|| Self::bad_field(name, "a string"))
    }

    fn optional_text(params: &Value, name: &str) -> Result<Option<String>, MemoryError> {
        match params.get(name) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(text)) => Ok(Some(text.clone())),
            Some(_) => Err(Self::bad_field(name, "a string or null")),
        }
    }

    fn optional_bool(params: &Value, name: &str, fallback: bool) -> Result<bool, MemoryError> {
        match params.get(name) {
            None | Some(Value::Null) => Ok(fallback),
            Some(Value::Bool(flag)) => Ok(*flag),
            Some(_) => Err(Self::bad_field(name, "a boolean")),
        }
    }

    fn draft(value: &Value) -> Result<MemoryDraft, MemoryError> {
        let scope_text = value
            .get("scope")
            .and_then(Value::as_str)
            .ok_or_else(|| Self::bad_field("draft.scope", "a string"))?;
        let scope = MemoryScope::parse(scope_text).ok_or_else(|| {
            Self::value_error(format!(
                "draft.scope {scope_text} is not one of user|workspace|persona|session"
            ))
        })?;
        let kind_text = value
            .get("kind")
            .and_then(Value::as_str)
            .ok_or_else(|| Self::bad_field("draft.kind", "a string"))?;
        let kind = MemoryKind::parse(kind_text).ok_or_else(|| {
            Self::value_error(format!(
                "draft.kind {kind_text} is not one of preference|fact|lesson|topic"
            ))
        })?;
        let origin_text = value
            .get("origin")
            .and_then(Value::as_str)
            .ok_or_else(|| Self::bad_field("draft.origin", "a string"))?;
        let origin = MemoryOrigin::parse(origin_text).ok_or_else(|| {
            Self::value_error(format!(
                "draft.origin {origin_text} is not one of explicit_user|observed_tool|extracted|legacy_import"
            ))
        })?;
        let source_refs: Vec<SourceRef> = match value.get("sourceRefs") {
            None | Some(Value::Null) => Vec::new(),
            Some(Value::Array(items)) => items
                .iter()
                .map(|item| {
                    serde_json::from_value(item.clone())
                        .map_err(|error| Self::value_error(format!("draft.sourceRefs: {error}")))
                })
                .collect::<Result<Vec<_>, _>>()?,
            Some(_) => return Err(Self::bad_field("draft.sourceRefs", "an array")),
        };
        Ok(MemoryDraft {
            scope,
            scope_id: value
                .get("scopeId")
                .and_then(Value::as_str)
                .ok_or_else(|| Self::bad_field("draft.scopeId", "a string"))?
                .to_string(),
            kind,
            text: value
                .get("text")
                .and_then(Value::as_str)
                .ok_or_else(|| Self::bad_field("draft.text", "a string"))?
                .to_string(),
            origin,
            source_refs,
            subject_key: Self::optional_text(value, "subjectKey")?,
            predicate_key: Self::optional_text(value, "predicateKey")?,
            valid_from: Self::optional_text(value, "validFrom")?,
            valid_until: Self::optional_text(value, "validUntil")?,
            pinned: Self::optional_bool(value, "pinned", false)?,
            observed_at: Self::optional_text(value, "observedAt")?,
            source_digest: Self::optional_text(value, "sourceDigest")?,
            source_path: Self::optional_text(value, "sourcePath")?,
        })
    }

    fn operation(params: &Value) -> Result<MemoryOperation, MemoryError> {
        let name = params
            .get("operation")
            .and_then(Value::as_str)
            .ok_or_else(|| Self::bad_field("operation", "a string"))?;
        let entry_id = Self::optional_text(params, "entryId")?;
        let need_entry = || {
            entry_id
                .clone()
                .ok_or_else(|| Self::bad_field("entryId", "a string for this operation"))
        };
        match name {
            "add" => Ok(MemoryOperation::Add),
            "revise" => Ok(MemoryOperation::Revise {
                entry_id: need_entry()?,
            }),
            "archive" => Ok(MemoryOperation::Archive {
                entry_id: need_entry()?,
            }),
            "restore" => Ok(MemoryOperation::Restore {
                entry_id: need_entry()?,
            }),
            "forget" => Ok(MemoryOperation::Forget {
                entry_id: need_entry()?,
            }),
            "purge" => Ok(MemoryOperation::Purge {
                entry_id: need_entry()?,
            }),
            other => Err(Self::value_error(format!(
                "operation {other} is not one of add|revise|archive|restore|forget|purge"
            ))),
        }
    }

    fn reply_for(outcome: MemoryMutationOutcome) -> Value {
        match outcome {
            MemoryMutationOutcome::Applied(entry) => json!({
                "kind": "memoryMutation",
                "outcome": "applied",
                "entry": entry,
            }),
            MemoryMutationOutcome::Merged {
                entry,
                added_source,
            } => json!({
                "kind": "memoryMutation",
                "outcome": "merged",
                "entry": entry,
                "addedSource": added_source,
            }),
            MemoryMutationOutcome::Replayed { entry } => json!({
                "kind": "memoryMutation",
                "outcome": "replayed",
                "entry": entry,
            }),
            MemoryMutationOutcome::Conflict {
                current_revision,
                entry,
            } => json!({
                "kind": "memoryMutation",
                "outcome": "conflict",
                "currentRevision": current_revision,
                "entry": entry,
            }),
            MemoryMutationOutcome::Refused { reason, detail } => json!({
                "kind": "memoryMutation",
                "outcome": "refused",
                "reason": reason.as_str(),
                "detail": detail,
            }),
        }
    }

    pub fn lookup_scheduled(&self, params: &Value) -> Result<Value, MemoryError> {
        let mutation_id = Self::text(params, "mutationId")?;
        if !pet_store::memory::is_scheduled_mutation(&mutation_id)
            || params.as_object().is_none_or(|object| object.len() != 2)
        {
            return Err(Self::value_error("invalid scheduled mutation lookup"));
        }
        let draft = Self::draft(&params["draft"])?;
        if draft.scope != MemoryScope::Workspace
            || draft.kind != MemoryKind::Fact
            || draft.scope_id.is_empty()
        {
            return Err(Self::value_error(
                "scheduled mutation must name a workspace fact",
            ));
        }
        let mut result = self
            .store
            .memory_lookup_scheduled(&MemoryMutation {
                mutation_id,
                user_profile_id: self.user_profile_id(),
                expected_revision: None,
                operation: MemoryOperation::Add,
                draft: Some(draft),
            })
            .map_err(MemoryError::Store)?;
        result["kind"] = json!("scheduledMemoryLookup");
        Ok(result)
    }

    /// `memory.mutate`: one remembered line written, corrected, forgotten or purged.
    pub fn mutate(&self, params: &Value) -> Result<Value, MemoryError> {
        let mutation_id = Self::text(params, "mutationId")?;
        if mutation_id.starts_with("schedule-memory:")
            && !pet_store::memory::is_scheduled_mutation(&mutation_id)
        {
            return Err(Self::value_error("invalid scheduled mutation id"));
        }
        let operation = Self::operation(params)?;
        let draft = match params.get("draft") {
            None | Some(Value::Null) => None,
            Some(value) => Some(Self::draft(value)?),
        };
        let expected_revision = match params.get("expectedRevision") {
            None | Some(Value::Null) => None,
            Some(Value::Number(number)) => Some(number.as_u64().ok_or_else(|| {
                Self::bad_field("expectedRevision", "a non-negative integer or null")
            })?),
            Some(_) => {
                return Err(Self::bad_field(
                    "expectedRevision",
                    "a non-negative integer or null",
                ));
            }
        };
        let request = MemoryMutation {
            mutation_id,
            user_profile_id: self.user_profile_id(),
            expected_revision,
            operation,
            draft,
        };
        let outcome = match params.get("scheduleBinding") {
            None => self.store.memory_mutate(request),
            Some(value) if value.as_object().is_some_and(|fields| fields.len() == 2) => {
                self.store.memory_mutate_scheduled(
                    request,
                    Self::text(value, "receiptToken")?,
                    Self::text(value, "taskId")?,
                )
            }
            Some(_) => return Err(Self::value_error("invalid schedule binding")),
        }
        .map_err(MemoryError::Store)?;
        Ok(Self::reply_for(outcome))
    }

    /// `memory.query`: the rows the caller may see, bounded, and the marker that
    /// continues the answer.
    ///
    /// `scope` is optional; the three identity selectors are what make a non-user
    /// scope visible. Naming none of them is "no workspace / no persona", never
    /// "every workspace". `cursor` continues a page: it is opaque, it is bound to the
    /// filter set that minted it, and a request that changes one of those filters
    /// gets `-32602` instead of a page cut out of a different answer. That refusal is
    /// the point — a caller that cannot see all of its memory needs a stable walk
    /// through it, not a bigger `limit`.
    pub fn query(&self, params: &Value) -> Result<Value, MemoryError> {
        let scope = match params.get("scope") {
            None | Some(Value::Null) => None,
            Some(Value::String(text)) => Some(MemoryScope::parse(text).ok_or_else(|| {
                Self::value_error(format!(
                    "scope {text} is not one of user|workspace|persona|session"
                ))
            })?),
            Some(_) => return Err(Self::bad_field("scope", "a string or null")),
        };
        let limit = match params.get("limit") {
            None | Some(Value::Null) => 50u32,
            Some(Value::Number(number)) => number
                .as_u64()
                .map(|value| value.min(500) as u32)
                .ok_or_else(|| Self::bad_field("limit", "a non-negative integer"))?,
            Some(_) => return Err(Self::bad_field("limit", "a non-negative integer")),
        };
        let request = MemoryQuery {
            user_profile_id: self.user_profile_id(),
            scope,
            workspace_id: Self::optional_text(params, "workspaceId")?,
            persona_id: Self::optional_text(params, "personaId")?,
            session_id: Self::optional_text(params, "sessionId")?,
            text: Self::optional_text(params, "text")?,
            limit,
            include_archived: Self::optional_bool(params, "includeArchived", false)?,
        };
        let cursor = match Self::optional_text(params, "cursor")? {
            None => None,
            Some(text) => Some(
                MemoryCursor::decode(&text, &request)
                    .map_err(|error| Self::value_error(error.to_string()))?,
            ),
        };
        let result = self
            .store
            .memory_query_page(request, cursor)
            .map_err(MemoryError::Store)?;
        Ok(json!({
            "kind": "memoryQuery",
            "entries": result.entries,
            "truncated": result.truncated,
            "scopes": result.scopes.iter().map(|scope| scope.as_str()).collect::<Vec<_>>(),
            "nextCursor": result.next_cursor,
        }))
    }

    /// `memory.read`: one entry, or `null`. "Not yours" and "not there" are one answer.
    pub fn read(&self, params: &Value) -> Result<Value, MemoryError> {
        let entry_id = Self::text(params, "entryId")?;
        let entry = self
            .store
            .memory_read(&self.user_profile_id(), &entry_id)
            .map_err(MemoryError::Store)?;
        Ok(json!({"kind": "memoryRead", "entry": entry}))
    }

    /// `memory.observeFiles`: a workspace scanner reported the files it saw.
    ///
    /// A stored workspace fact whose recorded digest disagrees is marked `stale`
    /// (待复核). The text is not rewritten and the row is not deleted: the file stays
    /// the live authority, and the honest answer to "is this still true" is "look".
    pub fn observe_files(&self, params: &Value) -> Result<Value, MemoryError> {
        let items = params
            .get("observations")
            .and_then(Value::as_array)
            .ok_or_else(|| Self::bad_field("observations", "an array"))?;
        let mut observations = Vec::with_capacity(items.len());
        for item in items {
            observations.push(FileObservation {
                workspace_id: Self::text(item, "workspaceId")?,
                path: Self::text(item, "path")?,
                digest: Self::text(item, "digest")?,
                observed_at: Self::text(item, "observedAt")?,
            });
        }
        let report = self
            .store
            .memory_observe_files(&self.user_profile_id(), &observations)
            .map_err(MemoryError::Store)?;
        Ok(json!({
            "kind": "memoryObserve",
            "marked": report.marked,
            "entries": report.entries,
        }))
    }

    /// `memory.import`: one legacy batch, idempotent by `batchId`.
    pub fn import(&self, params: &Value) -> Result<Value, MemoryError> {
        let batch_id = Self::text(params, "batchId")?;
        let source_namespace = Self::text(params, "sourceNamespace")?;
        let source_digest = Self::text(params, "sourceDigest")?;
        let import_version = Self::text(params, "importVersion")?;
        let entries_value = params
            .get("entries")
            .and_then(Value::as_array)
            .ok_or_else(|| Self::bad_field("entries", "an array"))?;
        let mut entries = Vec::with_capacity(entries_value.len());
        for item in entries_value {
            entries.push(MemoryImportEntry {
                legacy_id: Self::text(item, "legacyId")?,
                draft: Self::draft(
                    item.get("draft")
                        .ok_or_else(|| Self::bad_field("entries[].draft", "an object"))?,
                )?,
                archived: Self::optional_bool(item, "archived", false)?,
                pinned: Self::optional_bool(item, "pinned", false)?,
                hits: match item.get("hits") {
                    None | Some(Value::Null) => 0,
                    Some(Value::Number(number)) => number.as_u64().unwrap_or(0),
                    Some(_) => return Err(Self::bad_field("entries[].hits", "an integer")),
                },
            });
        }
        let mut diagnostics = Vec::new();
        if let Some(items) = params.get("diagnostics").and_then(Value::as_array) {
            for item in items {
                diagnostics.push(MemoryImportDiagnostic {
                    legacy_id: Self::text(item, "legacyId")?,
                    reason: Self::text(item, "reason")?,
                    detail: item.get("detail").cloned().unwrap_or(Value::Null),
                });
            }
        }
        let outcome = self
            .store
            .memory_import(
                &self.user_profile_id(),
                MemoryImportBatch {
                    batch_id,
                    source_namespace,
                    source_digest,
                    import_version,
                    entries,
                    diagnostics,
                },
            )
            .map_err(MemoryError::Store)?;
        Ok(match outcome {
            MemoryImportOutcome::Applied {
                imported,
                merged,
                skipped,
                receipt,
            } => json!({
                "kind": "memoryImport",
                "outcome": "applied",
                "imported": imported,
                "merged": merged,
                "skipped": skipped,
                "receipt": receipt,
            }),
            MemoryImportOutcome::Replayed { receipt } => json!({
                "kind": "memoryImport",
                "outcome": "replayed",
                "imported": receipt.imported,
                "merged": receipt.merged,
                "skipped": receipt.skipped,
                "receipt": receipt,
            }),
        })
    }

    /// The import receipts this profile holds (the migration's audit surface).
    pub fn imports(&self) -> Result<Value, MemoryError> {
        let rows = self
            .store
            .memory_imports(&self.user_profile_id())
            .map_err(MemoryError::Store)?;
        Ok(json!({"kind": "memoryImports", "receipts": rows}))
    }

    /// One entry plus its change ledger, for a diagnostic view.
    pub fn history(&self, params: &Value) -> Result<Value, MemoryError> {
        let entry_id = Self::text(params, "entryId")?;
        let user = self.user_profile_id();
        let entry: Option<MemoryEntry> = self
            .store
            .memory_read(&user, &entry_id)
            .map_err(MemoryError::Store)?;
        let changes = self
            .store
            .memory_changes(&user, &entry_id)
            .map_err(MemoryError::Store)?;
        Ok(json!({"kind": "memoryHistory", "entry": entry, "changes": changes}))
    }
}
