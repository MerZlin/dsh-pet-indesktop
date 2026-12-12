//! `pet-store`: the authoritative per-profile store.
//!
//! One file, one writer, one lease. Everything a client can observe comes from
//! here: acceptance receipts, the durable→published event ladder, the operation
//! and turn state used by recovery, and the content-addressed blobs events point
//! at. Reads use a read-only connection; writes are serialised onto a single
//! writer thread so "one writer per profile" is structural, not a convention.

pub mod blob;
pub mod branch;
mod c4_revocation;
pub mod cache_epoch;
pub mod config;
pub mod error;
pub mod failpoint;
pub mod goals;
mod history_memory;
mod history_proof;
pub mod import;
pub mod lease;
pub mod memory;
pub mod recovery;
pub mod retention;
mod rewind;
pub mod schedule_receipt;
pub mod schema;
pub mod tasks;

use std::any::Any;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{self, Sender};
use std::sync::{Arc, Mutex};

use rusqlite::{Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::canonical::{canonicalize, is_digest, payload_digest};
use pet_kernel::event::{
    validate_event, Category, EventEnvelope, FsyncScope, OperationState, Stage, TerminalState,
};
use pet_kernel::ids::{DedupKey, Identity};
use pet_kernel::ports::{
    AcceptOutcome, AcceptanceReceipt, RECEIPT_STATUS_ACCEPTED, RECEIPT_STATUS_ADMITTED,
};
use pet_kernel::time::now_rfc3339_millis;

pub use blob::BlobStore;
pub use branch::{
    BranchFork, BranchForkRequest, CanonicalHistory, LineageSegment, MAX_LINEAGE_DEPTH,
};
pub use c4_revocation::{C4_SOURCE_REVOCATION_BEFORE_COMMIT, KIND as C4_SOURCE_REVOCATION_KIND};
pub use config::{
    Activation, ConfigDocumentRow, ConfigMutationRow, ConfigPatchOutcome, ConfigPatchRequest,
};
pub use error::{classify_sqlite, CorruptionKind, StoreError, SubmissionConflictDetail};
pub use history_memory::{ApplicationVerdict, HistoryPage};
pub use import::{
    ImportBatch, ImportBundleRow, ImportDisposition, ImportEventRow, ImportEventSpec,
    ImportOutcome, ImportRecordRow, ImportRecordSpec, ImportSequence,
};
pub use lease::{LeaseGuard, LeaseHolder};
pub use memory::{
    FileObservationReport, MemoryChangeRow, MemoryCursor, MemoryCursorError, MemoryEntry,
    MemoryImportBatch, MemoryImportEntry, MemoryImportOutcome, MemoryImportRow, MemoryMutation,
    MemoryMutationOutcome, MemoryQuery, MemoryQueryResult,
};
pub use recovery::{AuditEntry, RecoveryReport, SequenceGap, TailTruncation};
pub use retention::{BranchPrune, PruneOutcome, RetentionPolicy};
pub use rewind::{RewindFacts, RewindLedgerRow, RewindReclaimOutcome};
pub use tasks::{TaskChildRow, TaskResultRow};

use schema::{
    db_path, format_path, BLOBS_DIR, FORMAT_MARKER, FORMAT_VERSION, MAX_READER_VERSION,
    MIN_READER_VERSION, RETENTION_SCHEMA_SQL, SCHEMA_SQL,
};

#[derive(Clone, Debug)]
pub struct StoreOptions {
    /// Profile root directory: database, lease, format sidecar and blobs live here.
    pub root: PathBuf,
    pub profile_id: String,
    pub instance_id: String,
    pub instance_epoch: u64,
    /// Only `ProcessKill` is claimed by the tests in this repository; `PowerLoss`
    /// is reserved for evidence from a real power-cut or injected VFS loss.
    pub fsync_scope: FsyncScope,
    /// Upper bound on how many tail rows a single recovery may drop.
    pub max_tail_rows: u64,
    /// Run a PASSIVE checkpoint after each publish batch instead of inside the
    /// commit path.
    pub checkpoint_after_publish: bool,
    /// The retention window this store honours, if any.
    ///
    /// `None` means "no policy was declared", which is not the same as "keep
    /// forever by policy": nothing is eligible, so `prune` is a no-op. Every caller
    /// that wants retention has to say so, and `hello` advertising
    /// `retentionEvents`/`retentionSeconds` then describes a window that really
    /// is enforced.
    pub retention: Option<RetentionPolicy>,
}

impl StoreOptions {
    pub fn new(root: impl Into<PathBuf>, profile_id: &str, instance_id: &str, epoch: u64) -> Self {
        StoreOptions {
            root: root.into(),
            profile_id: profile_id.to_string(),
            instance_id: instance_id.to_string(),
            instance_epoch: epoch,
            fsync_scope: FsyncScope::ProcessKill,
            max_tail_rows: 256,
            checkpoint_after_publish: true,
            retention: None,
        }
    }

    /// The same store with a retention window (the harness builds this from the
    /// limits it advertises in `hello`).
    pub fn with_retention(mut self, policy: RetentionPolicy) -> Self {
        self.retention = Some(policy);
        self
    }
}

/// An event the loop wants written. Sequence, watermark and transaction id are
/// assigned by the store inside the commit, never by the caller.
#[derive(Clone, Debug)]
pub struct NewEvent {
    pub event_id: String,
    pub category: Category,
    pub identity: Identity,
    pub payload: Value,
    pub recorded_at: String,
}

impl NewEvent {
    pub fn new(
        event_id: impl Into<String>,
        category: Category,
        identity: &Identity,
        payload: Value,
    ) -> NewEvent {
        NewEvent {
            event_id: event_id.into(),
            category,
            identity: identity.clone(),
            payload,
            recorded_at: now_rfc3339_millis(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AdmissionRecord {
    pub dedup_key: DedupKey,
    pub payload_digest: String,
    pub canonicalization_version: String,
    pub receipt_id: String,
    pub accepted_sequence: u64,
    pub accepted_at: String,
    pub status: String,
    pub admitted_event_id: Option<String>,
    pub admitted_at: Option<String>,
}

impl AdmissionRecord {
    pub fn receipt(&self) -> AcceptanceReceipt {
        AcceptanceReceipt {
            receipt_id: self.receipt_id.clone(),
            accepted_sequence: self.accepted_sequence,
            accepted_at: self.accepted_at.clone(),
            payload_digest: self.payload_digest.clone(),
            status: RECEIPT_STATUS_ACCEPTED.to_string(),
            result_ref: self.admitted_event_id.clone(),
            // The turn is known only to whoever started it (`start_turn` returns it);
            // the admission row is written when the turn's first event lands, so a
            // caller that needs the turn id asks the harness rather than the store.
            turn_id: None,
        }
    }

    pub fn is_admitted(&self) -> bool {
        self.status == RECEIPT_STATUS_ADMITTED
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OperationRow {
    pub operation_id: String,
    pub session_id: String,
    pub branch_id: String,
    pub turn_id: String,
    pub state: OperationState,
    pub updated_at: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnRow {
    pub turn_id: String,
    pub session_id: String,
    pub branch_id: String,
    pub submission_id: Option<String>,
    pub started_at: String,
    pub terminal_state: Option<String>,
    pub terminal_event_id: Option<String>,
    pub terminal_at: Option<String>,
}

/// The most recent published `turn_terminal` of a branch, reduced to the three
/// fields a listing needs.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionTerminalRow {
    pub turn_id: String,
    pub terminal_state: String,
    pub recorded_at: String,
}

/// One discovered `(session, branch)` pair inside a profile.
///
/// The two watermarks are reported separately on purpose: `last_sequence` is the
/// durable one and `last_published_sequence` the published one, so a caller can
/// tell "there is work a subscriber has not seen yet" from "this branch ended".
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionSummaryRow {
    pub session_id: String,
    pub branch_id: String,
    pub updated_at: String,
    pub last_sequence: u64,
    pub last_published_sequence: u64,
    pub event_count: u64,
    pub terminal: Option<SessionTerminalRow>,
}

/// A unit of work for the single writer thread: it runs against the one write
/// A job the writer thread runs exactly once. Most writes are in this shape, and
/// keeping it separate is what lets those closures consume what they captured.
type JobOnce = Box<dyn FnOnce(&mut Connection) -> Result<Box<dyn Any + Send>, StoreError> + Send>;
/// A job that may be repeated. `FnMut`, never `FnOnce`: a job that cannot be repeated
/// must not be repeated, and the compiler enforces the distinction instead of a comment.
type JobMut = Box<dyn FnMut(&mut Connection) -> Result<Box<dyn Any + Send>, StoreError> + Send>;
type JobReply = Sender<Result<Box<dyn Any + Send>, StoreError>>;

/// How many times one write may be attempted when another connection holds the lock.
///
/// Not a substitute for `busy_timeout`: SQLite already waits 5 s per attempt, so this
/// bridges a lock held for roughly 15 s and nothing longer. Its job is to keep a
/// momentary conflict from becoming a lost turn — the finalize path cannot re-derive a
/// terminal it failed to write — while staying bounded so a genuinely stuck holder
/// still surfaces as a diagnosable failure instead of an endless wait.
const LOCK_RETRY_ATTEMPTS: usize = 3;

/// The pause before attempt 2 and attempt 3. Short on purpose: the wait that matters
/// is `busy_timeout` inside SQLite; this only breaks the symmetry between two
/// contenders that would otherwise retry in lockstep.
const LOCK_RETRY_BACKOFF_MS: [u64; LOCK_RETRY_ATTEMPTS - 1] = [50, 150];

/// What a caller is told when every attempt lost the lock.
///
/// The variant stays `Busy` (the classification is what the caller branches on), and the
/// text gains the three facts the raw driver message cannot carry: which write, how many
/// attempts, how long they took.
fn attempts_exhausted(
    label: &str,
    attempts: usize,
    waited: std::time::Duration,
    error: StoreError,
) -> StoreError {
    match error {
        StoreError::Busy(detail) => StoreError::Busy(format!(
            "{detail}; {label} gave up after {attempts} attempts over {:.1}s",
            waited.as_secs_f64()
        )),
        other => other,
    }
}

enum Job {
    Once(JobOnce),
    Retrying(&'static str, JobMut),
}

struct WriterHandle {
    tx: Option<Sender<(Job, JobReply)>>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl WriterHandle {
    fn start(mut connection: Connection) -> Result<WriterHandle, StoreError> {
        let (tx, rx) = mpsc::channel::<(Job, JobReply)>();
        let thread = std::thread::Builder::new()
            .name("pet-store-writer".to_string())
            .spawn(move || {
                while let Ok((job, reply)) = rx.recv() {
                    let result = match job {
                        Job::Once(job) => job(&mut connection),
                        Job::Retrying(label, mut job) => {
                            let started = std::time::Instant::now();
                            let mut attempt = 1;
                            loop {
                                match job(&mut connection) {
                                    Err(error)
                                        if error.is_lock_conflict()
                                            && attempt < LOCK_RETRY_ATTEMPTS =>
                                    {
                                        std::thread::sleep(std::time::Duration::from_millis(
                                            LOCK_RETRY_BACKOFF_MS[attempt - 1],
                                        ));
                                        attempt += 1;
                                    }
                                    // The last answer is rewritten rather than returned
                                    // as-is: "which write, how many attempts, how long"
                                    // is what turns `database is locked` into a fact a
                                    // reader can act on, and the caller's log line is the
                                    // only place it will ever appear.
                                    Err(error) if error.is_lock_conflict() => {
                                        break Err(attempts_exhausted(
                                            label,
                                            attempt,
                                            started.elapsed(),
                                            error,
                                        ));
                                    }
                                    other => break other,
                                }
                            }
                        }
                    };
                    let _ = reply.send(result);
                }
            })
            .map_err(|error| StoreError::Io(format!("cannot start writer thread: {error}")))?;
        Ok(WriterHandle {
            tx: Some(tx),
            thread: Some(thread),
        })
    }

    fn run<T, F>(&self, job: F) -> Result<T, StoreError>
    where
        T: Send + 'static,
        F: FnOnce(&mut Connection) -> Result<T, StoreError> + Send + 'static,
    {
        let boxed: JobOnce = Box::new(move |connection| {
            let value = job(connection)?;
            Ok(Box::new(value) as Box<dyn Any + Send>)
        });
        self.submit(Job::Once(boxed))
    }

    /// A write that is safe to repeat: one transaction, or one statement whose effect
    /// is the same when applied twice. Those two shapes are the reason a lock conflict
    /// can be retried at all — a job that committed and *then* failed would double-apply.
    ///
    /// Only the turn-lifecycle writes use this: `append_events` and `publish_through`
    /// are each one transaction, and `record_turn_start` / `admit_submission` /
    /// `record_turn_terminal` are single idempotent statements. Everything else keeps
    /// [`WriterHandle::run`], so no write path gains a repeat it was not audited for.
    fn run_retrying<T, F>(&self, label: &'static str, job: F) -> Result<T, StoreError>
    where
        T: Send + 'static,
        F: FnMut(&mut Connection) -> Result<T, StoreError> + Send + 'static,
    {
        let mut job = job;
        let boxed: JobMut = Box::new(move |connection| {
            let value = job(connection)?;
            Ok(Box::new(value) as Box<dyn Any + Send>)
        });
        self.submit(Job::Retrying(label, boxed))
    }

    fn submit<T>(&self, job: Job) -> Result<T, StoreError>
    where
        T: Send + 'static,
    {
        let (reply_tx, reply_rx) = mpsc::channel();
        self.tx
            .as_ref()
            .expect("live writer has a sender")
            .send((job, reply_tx))
            .map_err(|_| StoreError::IllegalState("writer thread has stopped".to_string()))?;
        let result = reply_rx
            .recv()
            .map_err(|_| StoreError::IllegalState("writer thread dropped the reply".to_string()))?;
        let boxed = result?;
        boxed
            .downcast::<T>()
            .map(|value| *value)
            .map_err(|_| StoreError::IllegalState("writer reply has the wrong type".to_string()))
    }
}

impl Drop for WriterHandle {
    fn drop(&mut self) {
        drop(self.tx.take());
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

struct Inner {
    options: StoreOptions,
    /// The epoch this process actually holds, resolved from the store so it
    /// strictly increases across restarts (see `resolve_instance_epoch`).
    epoch: u64,
    writer: WriterHandle,
    reader: Mutex<Connection>,
    blobs: BlobStore,
    history_proof_key: [u8; 32],
    lease: Mutex<LeaseGuard>,
    report: RecoveryReport,
    /// Serializes retention passes: two passes must not collect the same blob and
    /// both conclude it is unreferenced.
    pruning: std::sync::atomic::AtomicBool,
    /// Read leases over blob digests. See [`DigestLeases`]: a read and a collection
    /// of the same digest are ordered by this, not by the event log, because the
    /// collection is what is deleting from the log.
    blob_leases: BlobLeases,
    /// The children this **process** is really running (task ids), per store.
    ///
    /// Not durable, and not a claim about any row: it is the one fact recovery cannot read out of
    /// the database — "the child that row describes is alive right now, in this process". Two
    /// services sharing one store share this set, so a second service's recovery pass leaves the
    /// first one's live children alone; a new process starts empty, which is exactly why its pass
    /// settles the previous process' leftovers.
    task_liveness: Mutex<std::collections::BTreeSet<String>>,
}

/// Which digests are being read right now, and which one a collection has claimed.
///
/// This is deliberately not a reference count and not a copy of the reference graph:
/// it holds no digest that is not inside a call, and it says nothing about whether a
/// digest *should* be readable — that stays `Store::blob_is_referenced`. Its single
/// job is mutual exclusion between one read and the collection of one digest, so a
/// client that passed the reference check cannot have the bytes removed from under
/// it, and a client that arrives during a collection waits and is then answered from
/// the post-collection log instead of racing it.
///
/// `dim` pins the same window with a set instead of a lock: a run whose report is
/// in flight sits in `Shared.reporting` and retention keeps it
/// (`crates/dim-agent-scheduler/src/engine.rs:388`), and the pass only starts after
/// that set no longer names it (`:312-313`).
#[derive(Default)]
struct DigestLeases {
    readers: std::collections::HashMap<String, usize>,
    collecting: std::collections::HashSet<String>,
}

#[derive(Default)]
struct BlobLeases {
    state: Mutex<DigestLeases>,
    wake: std::sync::Condvar,
}

impl BlobLeases {
    /// A mutex guard that survives a panicking peer: a read that panicked mid-flight
    /// must not leave the collector waiting on a poisoned lock forever.
    fn state(&self) -> std::sync::MutexGuard<'_, DigestLeases> {
        self.state
            .lock()
            .unwrap_or_else(|poison| poison.into_inner())
    }
}

/// What [`Store::read_referenced_blob`] found.
#[derive(Debug)]
pub enum ReferencedBlob {
    /// The bytes, hash-verified by the store.
    Bytes(Vec<u8>),
    /// No event of this profile references the digest any more: the read is refused
    /// as "not referenced", which is a different answer from "missing".
    Unreferenced,
}

/// A digest held for one read. Dropping it ends the read.
struct BlobReadLease {
    inner: Arc<Inner>,
    digest: String,
}

impl Drop for BlobReadLease {
    fn drop(&mut self) {
        let leases = &self.inner.blob_leases;
        let mut state = leases.state();
        if let Some(count) = state.readers.get_mut(&self.digest) {
            *count = count.saturating_sub(1);
            if *count == 0 {
                state.readers.remove(&self.digest);
            }
        }
        leases.wake.notify_all();
    }
}

/// A digest claimed by the collector. Dropping it releases the claim.
struct BlobCollectLease {
    inner: Arc<Inner>,
    digest: String,
}

impl Drop for BlobCollectLease {
    fn drop(&mut self) {
        let leases = &self.inner.blob_leases;
        let mut state = leases.state();
        state.collecting.remove(&self.digest);
        leases.wake.notify_all();
    }
}

#[derive(Clone)]
pub struct Store {
    inner: Arc<Inner>,
}

impl std::fmt::Debug for Store {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("Store")
            .field("root", &self.inner.options.root)
            .field("profileId", &self.inner.options.profile_id)
            .field("instanceEpoch", &self.inner.options.instance_epoch)
            .finish()
    }
}

impl Store {
    pub fn open(options: StoreOptions) -> Result<Store, StoreError> {
        std::fs::create_dir_all(&options.root)
            .map_err(|error| StoreError::Io(format!("cannot create store root: {error}")))?;
        let path = db_path(&options.root);
        let freshly_created = !path.is_file();
        // The epoch belongs to the store, not to the caller: a restart of the same
        // profile must move it forward, and the lease holder has to name the epoch
        // it actually holds.
        let epoch = resolve_instance_epoch(&path, options.instance_epoch);
        let holder = LeaseHolder {
            profile_id: options.profile_id.clone(),
            instance_id: options.instance_id.clone(),
            instance_epoch: epoch,
            pid: std::process::id(),
            started_at: now_rfc3339_millis(),
            executable: std::env::current_exe()
                .map(|path| path.display().to_string())
                .unwrap_or_else(|_| "unknown".to_string()),
        };
        let lease = LeaseGuard::acquire(&options.root, holder)?;
        let mut connection = open_connection(&path)?;
        apply_pragmas(&connection, &options)?;

        if freshly_created {
            connection
                .execute_batch(SCHEMA_SQL)
                .map_err(|error| classify_sqlite(&error))?;
            connection
                .execute(
                    "INSERT INTO meta (key, value) VALUES ('format_version', ?1)",
                    [FORMAT_VERSION.to_string()],
                )
                .map_err(|error| classify_sqlite(&error))?;
            connection
                .execute(
                    "INSERT INTO meta (key, value) VALUES ('format_marker', ?1)",
                    [FORMAT_MARKER],
                )
                .map_err(|error| classify_sqlite(&error))?;
            connection
                .execute(
                    "INSERT INTO meta (key, value) VALUES ('tx_counter', '0')",
                    [],
                )
                .map_err(|error| classify_sqlite(&error))?;
            connection
                .execute(
                    "INSERT INTO meta (key, value) VALUES ('profile_id', ?1)",
                    [options.profile_id.clone()],
                )
                .map_err(|error| classify_sqlite(&error))?;
            connection
                .execute(
                    "INSERT INTO meta (key, value) VALUES ('instance_epoch', ?1)",
                    [epoch.to_string()],
                )
                .map_err(|error| classify_sqlite(&error))?;
            recovery::write_format_sidecar(
                &options.root,
                &options.instance_id,
                serde_json::json!({"tables": 6, "formatVersion": FORMAT_VERSION}),
            )?;
        } else {
            persist_instance_epoch(&connection, epoch)?;
        }
        if !freshly_created && !format_path(&options.root).is_file() {
            recovery::write_format_sidecar(
                &options.root,
                &options.instance_id,
                serde_json::json!({"tables": 6, "formatVersion": FORMAT_VERSION}),
            )?;
        }

        // Additive tables: created on every open so a store made before the
        // import feature can still receive a bundle (see `schema::IMPORT_SCHEMA_SQL`).
        import::ensure_schema(&connection)?;
        // The retention floor table is additive for the same reason: it records what
        // a policy prune removed, and an older build that never prunes simply ignores
        // it. No existing row or column changes meaning, so `format_version` holds.
        connection
            .execute_batch(schema::HISTORY_VIEW_SQL)
            .map_err(|error| classify_sqlite(&error))?;
        connection
            .execute_batch(RETENTION_SCHEMA_SQL)
            .map_err(|error| classify_sqlite(&error))?;
        // C4 source refusals are an additive audit kind; their unique index is created on
        // every open so an index failure refuses the store instead of leaving lookups
        // that could answer "not revoked" without the constraint that makes them exact.
        connection
            .execute_batch(schema::C4_SOURCE_REVOCATION_SCHEMA_SQL)
            .map_err(|error| classify_sqlite(&error))?;
        // Configuration documents are additive for the same reason: an older build
        // that never reads them ignores them, and no existing row or column changes
        // meaning (see `config::SCHEMA_SQL`).
        config::ensure_schema(&connection)?;
        // Memory is additive for the same reason: its three tables are a fact domain of
        // their own (design §15.2/§16.2), so a build that never reads them ignores them
        // and no existing row changes meaning.
        memory::ensure_schema(&connection)?;
        history_memory::ensure_change_boundary(&connection)?;
        schedule_receipt::ensure_schema(&connection)?;
        // Task facts are additive for exactly the same reason and for one more: a child that
        // was still running when the process died is a side effect of unknown state, and the
        // retention window must not be able to prune the evidence that says so.
        tasks::ensure_schema(&connection)?;
        goals::ensure_schema(&connection)?;
        rewind::ensure_schema(&connection)?;

        let report = recovery::verify_and_recover(
            &mut connection,
            &options.root,
            options.max_tail_rows,
            options.fsync_scope,
        )?;

        let blobs = BlobStore::open(&options.root.join(BLOBS_DIR))?;
        let history_proof_key = history_proof::load_key(&connection)?;
        let reader = open_reader(&path)?;
        let writer = WriterHandle::start(connection)?;
        Ok(Store {
            inner: Arc::new(Inner {
                options,
                epoch,
                writer,
                reader: Mutex::new(reader),
                blobs,
                history_proof_key,
                lease: Mutex::new(lease),
                report,
                pruning: std::sync::atomic::AtomicBool::new(false),
                blob_leases: BlobLeases::default(),
                task_liveness: Mutex::new(std::collections::BTreeSet::new()),
            }),
        })
    }

    pub fn root(&self) -> &Path {
        &self.inner.options.root
    }

    pub fn profile_id(&self) -> &str {
        &self.inner.options.profile_id
    }

    /// The epoch this process holds. Resolved from the store: a restart of the
    /// same profile always moves it forward, even if the caller asked for a lower
    /// number.
    pub fn instance_epoch(&self) -> u64 {
        self.inner.epoch
    }

    pub fn recovery_report(&self) -> &RecoveryReport {
        &self.inner.report
    }

    pub fn lease_holder(&self) -> Option<LeaseHolder> {
        self.inner
            .lease
            .lock()
            .ok()
            .map(|guard| guard.holder().clone())
    }

    pub fn blobs(&self) -> &BlobStore {
        &self.inner.blobs
    }

    pub fn put_blob(&self, bytes: &[u8]) -> Result<pet_kernel::BlobRef, StoreError> {
        self.inner.blobs.put(bytes)
    }

    /// Bytes behind a content address, already proven to hash to it.
    ///
    /// This is the raw read; it does **not** check that the profile's log references
    /// the digest, and it takes no read lease. The gate a client reads through is
    /// [`Store::read_referenced_blob`], which holds the lease the collector honours.
    pub fn get_blob(&self, digest: &str) -> Result<Vec<u8>, StoreError> {
        failpoint::hit(failpoint::BLOB_READ_AFTER_REFERENCE_CHECK);
        self.inner.blobs.get(digest)
    }

    /// The bytes of a digest this profile's log references, read under a lease the
    /// collector has to wait for.
    ///
    /// One call rather than "is it referenced?" followed by "give me the bytes":
    /// retention can delete the last record that references a digest at any moment,
    /// and between those two calls a collection may take the bytes away. The lease
    /// makes the order deterministic — the read wins and the collection follows it,
    /// or the collection wins and the read is told the digest is no longer
    /// referenced. `blob_missing` is reserved for bytes that are gone while a
    /// surviving record still points at them, which is a storage fault and not a
    /// race.
    pub fn read_referenced_blob(
        &self,
        profile_id: &str,
        digest: &str,
    ) -> Result<ReferencedBlob, StoreError> {
        let _lease = self.begin_blob_read(digest)?;
        if !self.blob_is_referenced(profile_id, digest)? {
            return Ok(ReferencedBlob::Unreferenced);
        }
        Ok(ReferencedBlob::Bytes(self.get_blob(digest)?))
    }

    /// Takes a read lease on `digest`, waiting while a collection holds it.
    fn begin_blob_read(&self, digest: &str) -> Result<BlobReadLease, StoreError> {
        // Validates the digest before anything is recorded under it.
        self.inner.blobs.path_for(digest)?;
        let leases = &self.inner.blob_leases;
        let mut state = leases.state();
        while state.collecting.contains(digest) {
            state = leases
                .wake
                .wait(state)
                .unwrap_or_else(|poison| poison.into_inner());
        }
        *state.readers.entry(digest.to_string()).or_insert(0) += 1;
        Ok(BlobReadLease {
            inner: Arc::clone(&self.inner),
            digest: digest.to_string(),
        })
    }

    /// Claims `digest` for collection, waiting for any read already inside it.
    fn begin_blob_collect(&self, digest: &str) -> Result<BlobCollectLease, StoreError> {
        self.inner.blobs.path_for(digest)?;
        let leases = &self.inner.blob_leases;
        let mut state = leases.state();
        while state.readers.contains_key(digest) || state.collecting.contains(digest) {
            state = leases
                .wake
                .wait(state)
                .unwrap_or_else(|poison| poison.into_inner());
        }
        state.collecting.insert(digest.to_string());
        Ok(BlobCollectLease {
            inner: Arc::clone(&self.inner),
            digest: digest.to_string(),
        })
    }

    // -- acceptance ------------------------------------------------------

    /// Idempotent acceptance: same key + same canonical digest returns the
    /// original receipt; same key + different digest is a conflict that leaves
    /// the original record untouched. `client_digest` is checked, never trusted.
    pub fn accept_submission(
        &self,
        dedup: &DedupKey,
        payload: &Value,
        receipt_id: &str,
        client_digest: Option<&str>,
    ) -> Result<AcceptOutcome, StoreError> {
        dedup.validate().map_err(StoreError::IllegalState)?;
        if !pet_kernel::is_namespaced_id(receipt_id) {
            return Err(StoreError::IllegalState(format!(
                "receipt id is not namespaced: {receipt_id:?}"
            )));
        }
        let digest = payload_digest(payload)
            .map_err(|error| StoreError::IllegalState(format!("payload: {error}")))?;
        if let Some(client) = client_digest {
            if client != digest {
                return Err(StoreError::IllegalState(format!(
                    "client payloadDigest {client} does not match canonical {digest}"
                )));
            }
        }
        let key = dedup.storage_key();
        let dedup = dedup.clone();
        let receipt_id = receipt_id.to_string();
        self.inner.writer.run(move |connection| {
            // `Immediate`, not the default `Deferred`: a deferred transaction takes no
            // lock at `BEGIN`, so its first write is a read→write upgrade — and SQLite
            // answers that upgrade with `SQLITE_BUSY` without invoking the busy handler
            // (measured: 194 µs against the 5 046 ms an autocommit write waits). Taking
            // the lock up front is what makes `busy_timeout` apply to this write at all,
            // and it is what both upstream references do
            // (`dim/crates/dim-app-server/src/storage/sqlite.rs:616-625`,
            // `zcode .../migration-runner.ts:99`).
            let transaction = connection
                .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
                .map_err(|error| classify_sqlite(&error))?;
            let (_, deleted) = history_memory::boundary(&transaction, &dedup.profile_id,
                &dedup.backend_id, &dedup.session_id)?;
            if deleted {
                return Err(StoreError::IllegalState("session history has been deleted".into()));
            }
            let existing = load_admission(&transaction, &key)?;
            if let Some(record) = existing {
                if record.payload_digest == digest {
                    return Ok(AcceptOutcome::Duplicate(record.receipt()));
                }
                return Ok(AcceptOutcome::Conflict {
                    dedup_key: dedup,
                    stored_digest: record.payload_digest.clone(),
                    offered_digest: digest,
                    receipt: record.receipt(),
                });
            }
            // A receipt id identifies one acceptance record. Reusing it for a
            // different dedup key is a caller bug; say so instead of leaking a
            // raw `UNIQUE constraint failed` to the client.
            let owner: Option<String> = transaction
                .query_row(
                    "SELECT dedup_key FROM acceptances WHERE receipt_id = ?1",
                    [&receipt_id],
                    |row| row.get(0),
                )
                .ok();
            if let Some(owner) = owner {
                return Err(StoreError::IllegalState(format!(
                    "receipt id {receipt_id:?} already belongs to another dedup key ({}), receipts are per-scope records",
                    &pet_kernel::canonical::sha256_hex(owner.as_bytes())[..8]
                )));
            }
            let accepted_sequence: i64 = transaction
                .query_row(
                    "SELECT COALESCE(MAX(accepted_sequence), 0) + 1 FROM acceptances",
                    [],
                    |row| row.get(0),
                )
                .map_err(|error| classify_sqlite(&error))?;
            let accepted_at = now_rfc3339_millis();
            transaction
                .execute(
                    "INSERT INTO acceptances (dedup_key, profile_id, backend_id, session_id, \
                     branch_id, submission_id, payload_digest, canonicalization_version, \
                     receipt_id, accepted_sequence, accepted_at, status) \
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
                    rusqlite::params![
                        key,
                        dedup.profile_id,
                        dedup.backend_id,
                        dedup.session_id,
                        dedup.branch_id,
                        dedup.submission_id,
                        digest,
                        pet_kernel::canonical::CANONICALIZATION_VERSION,
                        receipt_id,
                        accepted_sequence,
                        accepted_at,
                        RECEIPT_STATUS_ACCEPTED,
                    ],
                )
                .map_err(|error| classify_sqlite(&error))?;
            transaction
                .commit()
                .map_err(|error| classify_sqlite(&error))?;
            Ok(AcceptOutcome::New(AcceptanceReceipt {
                receipt_id,
                accepted_sequence: accepted_sequence as u64,
                accepted_at,
                payload_digest: digest,
                status: RECEIPT_STATUS_ACCEPTED.to_string(),
                result_ref: None,
                turn_id: None,
            }))
        })
    }

    pub fn admission(&self, dedup: &DedupKey) -> Result<Option<AdmissionRecord>, StoreError> {
        let key = dedup.storage_key();
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT profile_id, backend_id, session_id, branch_id, submission_id, \
                 payload_digest, canonicalization_version, receipt_id, accepted_sequence, \
                 accepted_at, status, admitted_event_id, admitted_at \
                 FROM acceptances WHERE dedup_key = ?1",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let mut rows = statement
            .query([key])
            .map_err(|error| classify_sqlite(&error))?;
        match rows.next().map_err(|error| classify_sqlite(&error))? {
            Some(row) => Ok(Some(AdmissionRecord {
                dedup_key: DedupKey {
                    profile_id: row.get(0).map_err(|error| classify_sqlite(&error))?,
                    backend_id: row.get(1).map_err(|error| classify_sqlite(&error))?,
                    session_id: row.get(2).map_err(|error| classify_sqlite(&error))?,
                    branch_id: row.get(3).map_err(|error| classify_sqlite(&error))?,
                    submission_id: row.get(4).map_err(|error| classify_sqlite(&error))?,
                },
                payload_digest: row.get(5).map_err(|error| classify_sqlite(&error))?,
                canonicalization_version: row.get(6).map_err(|error| classify_sqlite(&error))?,
                receipt_id: row.get(7).map_err(|error| classify_sqlite(&error))?,
                accepted_sequence: row
                    .get::<_, i64>(8)
                    .map_err(|error| classify_sqlite(&error))?
                    as u64,
                accepted_at: row.get(9).map_err(|error| classify_sqlite(&error))?,
                status: row.get(10).map_err(|error| classify_sqlite(&error))?,
                admitted_event_id: row.get(11).map_err(|error| classify_sqlite(&error))?,
                admitted_at: row.get(12).map_err(|error| classify_sqlite(&error))?,
            })),
            None => Ok(None),
        }
    }

    /// Advances `accepted → admitted` against the event that actually entered the
    /// log. Idempotent for the same event; a different event for the same
    /// submission is an error, not a silent second admission.
    ///
    /// That idempotence is what puts it on the bounded retry path with the other
    /// turn-lifecycle writes. The turn cannot continue without this row — the admission
    /// is what says the submission entered the log — so a lock another connection holds
    /// for a few seconds must cost the turn a wait, not its terminal. On
    /// [`WriterHandle::run`] it cost exactly one `busy_timeout` (5 s) and then failed the
    /// turn with a bare `storage_busy`, i.e. before the store's own retry budget was
    /// spent; `concurrent_finalize`'s lock cases release on the store's own exhaustion
    /// record and therefore had none to wait for.
    pub fn admit_submission(
        &self,
        dedup: &DedupKey,
        event_id: &str,
        now: &str,
    ) -> Result<(), StoreError> {
        let key = dedup.storage_key();
        let event_id = event_id.to_string();
        let now = now.to_string();
        self.inner
            .writer
            .run_retrying("admit_submission", move |connection| {
                let status: Option<(String, Option<String>)> = connection
                    .query_row(
                        "SELECT status, admitted_event_id FROM acceptances WHERE dedup_key = ?1",
                        [&key],
                        |row| Ok((row.get(0)?, row.get(1)?)),
                    )
                    .ok();
                match status {
                    None => Err(StoreError::NotFound(format!(
                        "no acceptance record for dedup key {key:?}"
                    ))),
                    Some((status, admitted)) => {
                        if status == RECEIPT_STATUS_ADMITTED {
                            if admitted.as_deref() == Some(event_id.as_str()) {
                                return Ok(());
                            }
                            return Err(StoreError::IllegalState(format!(
                                "submission already admitted by {:?}, refusing {:?}",
                                admitted, event_id
                            )));
                        }
                        connection
                            .execute(
                                "UPDATE acceptances SET status = ?1, admitted_event_id = ?2, \
                                 admitted_at = ?3 WHERE dedup_key = ?4",
                                rusqlite::params![RECEIPT_STATUS_ADMITTED, event_id, now, key],
                            )
                            .map_err(|error| classify_sqlite(&error))?;
                        Ok(())
                    }
                }
            })
    }

    // -- events ----------------------------------------------------------

    /// Appends a batch in one FULL-synchronous transaction and returns the
    /// durable envelopes. Nothing here is visible to subscribers yet.
    pub fn append_events(&self, events: Vec<NewEvent>) -> Result<Vec<EventEnvelope>, StoreError> {
        self.append_events_transaction(events, None, Vec::new(), Vec::new(), false)
    }

    fn append_branch_declaration(&self, event: NewEvent) -> Result<Vec<EventEnvelope>, StoreError> {
        self.append_events_transaction(vec![event], None, Vec::new(), Vec::new(), true)
    }

    pub fn append_operation_settlement(
        &self,
        events: Vec<NewEvent>,
        projections: Vec<(String, OperationState)>,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        self.append_audited_operation_settlement(events, projections, Vec::new())
    }

    /// Applies the projections in order, so a batch can close an operation via
    /// Started -> Unknown -> Reconciled without committing the intermediate state.
    pub fn append_audited_operation_settlement(
        &self,
        events: Vec<NewEvent>,
        projections: Vec<(String, OperationState)>,
        audits: Vec<(&'static str, Value)>,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        if events.is_empty() {
            return if projections.is_empty() && audits.is_empty() {
                Ok(Vec::new())
            } else {
                Err(StoreError::IllegalState(
                    "operation settlement needs durable events".to_string(),
                ))
            };
        }
        self.append_events_transaction(events, None, projections, audits, false)
    }

    pub fn append_admitted_intent(
        &self,
        event: NewEvent,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        let submission = event.payload["submissionId"]
            .as_str()
            .ok_or_else(|| StoreError::IllegalState("intent must name its submission".into()))?;
        if event.category != Category::UserIntent {
            return Err(StoreError::IllegalState(
                "admission requires a user intent".into(),
            ));
        }
        let key = DedupKey::from_identity(&event.identity, submission).storage_key();
        self.append_events_transaction(vec![event], Some(key), Vec::new(), Vec::new(), false)
    }

    fn append_events_transaction(
        &self,
        events: Vec<NewEvent>,
        admission: Option<String>,
        operation_projections: Vec<(String, OperationState)>,
        audits: Vec<(&'static str, Value)>,
        checked_fork: bool,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        for event in &events {
            if !is_digest(&event.identity.profile_id) {
                // Cheap sanity gate before the writer thread: identity is validated
                // properly by validate_event below.
                let _ = event;
            }
        }
        if events.is_empty() {
            return Ok(Vec::new());
        }
        for event in &events {
            let probe = EventEnvelope {
                event_id: event.event_id.clone(),
                schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
                category: event.category,
                identity: event.identity.clone(),
                sequence: 1,
                watermark: pet_kernel::Watermark::durable(
                    &event.recorded_at,
                    "pending",
                    self.inner.options.fsync_scope,
                ),
                recorded_at: event.recorded_at.clone(),
                payload: event.payload.clone(),
            };
            validate_event(&probe).map_err(StoreError::IllegalState)?;
        }
        self.inner
            .writer
            .run_retrying("append_events", move |connection| {
                // A retry must start from the same events, so the batch is re-derived per
                // attempt instead of consumed by the first one. The copy is the price of
                // being repeatable; it is one `Vec` per attempt, against a transaction that
                // costs thousands of microseconds.
                let events = events.clone();
                // `Immediate`, not the default `Deferred`: a deferred transaction takes no
                // lock at `BEGIN`, so its first write is a read→write upgrade — and SQLite
                // answers that upgrade with `SQLITE_BUSY` without invoking the busy handler
                // (measured: 194 µs against the 5 046 ms an autocommit write waits). Taking
                // the lock up front is what makes `busy_timeout` apply to this write at all,
                // and it is what both upstream references do
                // (`dim/crates/dim-app-server/src/storage/sqlite.rs:616-625`,
                // `zcode .../migration-runner.ts:99`).
                let transaction = connection
                    .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
                    .map_err(|error| classify_sqlite(&error))?;
                if admission.is_some() || events.iter().any(|event| event.category == Category::Branch) {
                    let identity = &events[0].identity;
                    if history_memory::boundary(&transaction, &identity.profile_id,
                                                &identity.backend_id, &identity.session_id)?.1 {
                        return Err(StoreError::IllegalState("session history has been deleted".into()));
                    }
                }
                if checked_fork {
                    branch::verify_visible_fork_anchor(&transaction, &events[0])?;
                }
                let counter: i64 = transaction
                    .query_row(
                        "SELECT value FROM meta WHERE key = 'tx_counter'",
                        [],
                        |row| row.get::<_, String>(0),
                    )
                    .map_err(|error| classify_sqlite(&error))?
                    .parse()
                    .map_err(|_| {
                        StoreError::IllegalState("tx_counter is not an integer".to_string())
                    })?;
                let counter = counter + 1;
                transaction
                    .execute(
                        "UPDATE meta SET value = ?1 WHERE key = 'tx_counter'",
                        [counter.to_string()],
                    )
                    .map_err(|error| classify_sqlite(&error))?;
                let transaction_id = format!("tx-{counter}-{}", now_rfc3339_millis());
                let durable_at = now_rfc3339_millis();
                let mut next_sequence: BTreeMap<(String, String), i64> = BTreeMap::new();
                let mut written = Vec::with_capacity(events.len());
                for event in events {
                    let branch = (
                        event.identity.session_id.clone(),
                        event.identity.branch_id.clone(),
                    );
                    let sequence = match next_sequence.get(&branch) {
                        Some(next) => *next,
                        None => {
                            // The floor matters here: after a policy prune removed the
                            // whole branch, `MAX(sequence)` is NULL and a fresh start at 1
                            // would mint sequence numbers a client's cursor still names.
                            let current: i64 = transaction
                                .query_row(
                                    "SELECT COALESCE(MAX(e.sequence), 0) FROM events e \
                                 WHERE e.session_id = ?1 AND e.branch_id = ?2",
                                    rusqlite::params![branch.0, branch.1],
                                    |row| row.get(0),
                                )
                                .map_err(|error| classify_sqlite(&error))?;
                            let floor =
                                retention::read_floor(&transaction, &branch.0, &branch.1)? as i64;
                            current.max(floor) + 1
                        }
                    };
                    next_sequence.insert(branch.clone(), sequence + 1);
                    let envelope = EventEnvelope {
                        event_id: event.event_id,
                        schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
                        category: event.category,
                        identity: event.identity,
                        sequence: sequence as u64,
                        watermark: pet_kernel::Watermark::durable(
                            &durable_at,
                            &transaction_id,
                            FsyncScope::ProcessKill,
                        ),
                        recorded_at: event.recorded_at,
                        payload: event.payload,
                    };
                    validate_event(&envelope).map_err(StoreError::IllegalState)?;
                    if let Some(key) = &admission {
                        let updated = transaction.execute(
                            "UPDATE acceptances SET status = ?1, admitted_event_id = ?2, admitted_at = ?3 \
                             WHERE dedup_key = ?4 AND status = ?5 AND admitted_event_id IS NULL \
                             AND receipt_id = ?6 AND payload_digest = ?7",
                            rusqlite::params![RECEIPT_STATUS_ADMITTED, envelope.event_id, durable_at,
                                key, RECEIPT_STATUS_ACCEPTED,
                                envelope.payload["acceptanceReceiptRef"].as_str(),
                                envelope.payload["payloadDigest"].as_str()],
                        ).map_err(|error| classify_sqlite(&error))?;
                        if updated != 1 {
                            return Err(StoreError::IllegalState("intent does not own an unadmitted acceptance".into()));
                        }
                    }
                    import::insert_event_row(&transaction, &envelope, &transaction_id)?;
                    if checked_fork {
                        transaction.execute("UPDATE events SET published_at=?1 WHERE event_id=?2",
                            rusqlite::params![durable_at, envelope.event_id],
                        ).map_err(|error| classify_sqlite(&error))?;
                    }
                    written.push(envelope);
                }
                for (id, state) in &operation_projections {
                    let before = if *state == OperationState::Reconciled { OperationState::Unknown } else { OperationState::Started };
                    let updated = transaction.execute(
                        "UPDATE operations SET state = ?1, updated_at = ?2 WHERE operation_id = ?3 AND state = ?4",
                        rusqlite::params![operation_state_name(*state), durable_at, id, operation_state_name(before)],
                    ).map_err(|error| classify_sqlite(&error))?;
                    if updated != 1 {
                        return Err(StoreError::IllegalState(format!("settlement no longer owns operation {id} in state {before:?}")));
                    }
                }
                for (kind, detail) in &audits {
                    recovery::record_audit(&transaction, kind, detail)?;
                }
                transaction
                    .commit()
                    .map_err(|error| classify_sqlite(&error))?;
                Ok(written)
            })
    }

    /// Publishes everything durable up to `through` for one branch, as its own
    /// step. A record is never visible before this call succeeds (invariant 2).
    pub fn publish_through(
        &self,
        session_id: &str,
        branch_id: &str,
        through: u64,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        let session_id = session_id.to_string();
        let branch_id = branch_id.to_string();
        let checkpoint = self.inner.options.checkpoint_after_publish;
        let published = self
            .inner
            .writer
            .run_retrying("publish_through", move |connection| {
                publish_rows(connection, &session_id, &branch_id, through)
            })?;
        if checkpoint && !published.is_empty() {
            let _ = self.inner.writer.run(|connection| {
                connection
                    .execute_batch("PRAGMA wal_checkpoint(PASSIVE);")
                    .map_err(|error| classify_sqlite(&error))?;
                Ok(())
            });
        }
        Ok(published)
    }

    /// The last published sequence for a branch — the `H` of an atomic attach.
    pub fn high_watermark(&self, session_id: &str, branch_id: &str) -> Result<u64, StoreError> {
        let reader = self.reader()?;
        let value: i64 = reader
            .query_row(
                "SELECT COALESCE(MAX(sequence), 0) FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND published_at IS NOT NULL",
                rusqlite::params![session_id, branch_id],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        Ok(value.max(0) as u64)
    }

    /// Highest durable sequence, published or not. Diagnostics only: a client
    /// must never be told this is visible history.
    pub fn durable_high_watermark(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<u64, StoreError> {
        let reader = self.reader()?;
        let value: i64 = reader
            .query_row(
                "SELECT COALESCE(MAX(sequence), 0) FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2",
                rusqlite::params![session_id, branch_id],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        Ok(value.max(0) as u64)
    }

    // -- retention -------------------------------------------------------

    /// The retention window this store enforces, if the opener declared one.
    pub fn retention_policy(&self) -> Option<RetentionPolicy> {
        self.inner.options.retention
    }

    /// The floor this branch was pruned through (`0` when never pruned).
    pub fn retention_floor(&self, session_id: &str, branch_id: &str) -> Result<u64, StoreError> {
        let reader = self.reader()?;
        retention::read_floor(&reader, session_id, branch_id)
    }

    /// The oldest published sequence a cursor may resume from.
    ///
    /// With a floor this is `floor + 1` — the first record that still exists. Without
    /// one it is the branch's first published sequence, or `1` for an empty branch.
    /// A client below this gets `cursor_expired`, never an empty replay that looks
    /// like "you missed nothing" (ipc-v1 §8, U5).
    pub fn oldest_available(&self, session_id: &str, branch_id: &str) -> Result<u64, StoreError> {
        let floor = self.retention_floor(session_id, branch_id)?;
        if floor > 0 {
            return Ok(floor + 1);
        }
        let reader = self.reader()?;
        let first: Option<i64> = reader
            .query_row(
                "SELECT MIN(sequence) FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND published_at IS NOT NULL",
                rusqlite::params![session_id, branch_id],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        Ok(first.map(|value| value.max(1) as u64).unwrap_or(1))
    }

    /// One bounded retention pass under the configured window.
    ///
    /// Two fact domains age in this one pass, both on the same declared time window:
    /// the event log, and the rewind (undo) copies of complete turns. They are not
    /// the same promise — an undo copy is what the user presses "undo" on — so the
    /// rewind half has its own eligibility rules (`rewind::reclaim`) and keeps
    /// anything it cannot prove is complete.
    ///
    /// Serialized against itself and against every append (it runs on the writer
    /// thread), so a pass can never delete a row a commit is writing. A store with
    /// no policy declared keeps everything and reports a no-op pass: retention is a
    /// declared window, not a default behaviour.
    pub fn prune(&self) -> Result<PruneOutcome, StoreError> {
        self.prune_at(None)
    }

    /// The same pass with an injected clock.
    ///
    /// `now` is threaded in so the window can be checked at its boundary instead of
    /// waiting for it; production always passes the wall clock.
    pub fn prune_at(&self, now_millis: Option<u128>) -> Result<PruneOutcome, StoreError> {
        use std::sync::atomic::Ordering;
        let Some(policy) = self.inner.options.retention else {
            return Ok(PruneOutcome::default());
        };
        if self
            .inner
            .pruning
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            // Another pass is running. Reporting "nothing pending" would be a guess;
            // reporting pending keeps the caller's retry honest.
            return Ok(PruneOutcome {
                pending: true,
                ..PruneOutcome::default()
            });
        }
        let now = now_millis.unwrap_or_else(pet_kernel::time::now_epoch_millis);
        let profile = self.profile_id().to_string();
        let pass = self.inner.writer.run(move |connection| {
            let pass = retention::prune(connection, policy, now)?;
            // A bounded refusal cleanup rides on the same periodic pass. It deletes only
            // what the persistent history floor already proves unreachable; a query that
            // cannot answer leaves every refusal in place.
            c4_revocation::cleanup(connection, &profile, c4_revocation::CLEANUP_LIMIT)?;
            Ok(pass)
        });
        let result = match pass {
            Ok(pass) => pass,
            Err(error) => {
                self.inner.pruning.store(false, Ordering::SeqCst);
                return Err(error);
            }
        };
        // Blob collection needs the read connection's reference probe, so it runs here
        // rather than inside the writer. A digest that is still referenced — or whose
        // probe cannot answer — is kept: a probe that cannot answer never authorises
        // a delete.
        //
        // The commit that removed the rows has landed and the bytes are still all on
        // disk: this is the window a kill probe stops at, and it is stated as such.
        failpoint::hit(failpoint::RETENTION_AFTER_COMMIT_BEFORE_BLOB_GC);
        let mut outcome = result.outcome;
        for digest in retention::referenced_digests(&result.envelopes) {
            // Ordering against a reader that is already inside `blob.read` for this
            // digest, and against any second collection of it. The claim is released
            // by the lease, whatever the outcome below.
            let Ok(_lease) = self.begin_blob_collect(&digest) else {
                // An unusable digest cannot be probed, so its bytes stay.
                outcome.kept_blobs += 1;
                continue;
            };
            failpoint::hit(failpoint::RETENTION_BEFORE_BLOB_REMOVE);
            match self.blob_is_referenced(self.profile_id(), &digest) {
                Ok(false) => match self.inner.blobs.remove(&digest) {
                    Ok(true) => outcome.pruned_blobs += 1,
                    Ok(false) => outcome.kept_blobs += 1,
                    Err(_) => outcome.kept_blobs += 1,
                },
                Ok(true) => outcome.kept_blobs += 1,
                // The reference scan hit its own bound or the store refused the
                // question: keep the bytes. An unanswerable probe is not a licence.
                Err(_) => outcome.kept_blobs += 1,
            }
        }
        // The same declared window ages the rewind copies, on the same bounded
        // schedule: the copies are not the event log, but they are the same promise
        // ("this is how long we keep it") and the same trigger ("a settled turn").
        let reclaimed = match self.rewind_reclaim_at(now) {
            Ok(reclaimed) => reclaimed,
            Err(error) => {
                self.inner.pruning.store(false, Ordering::SeqCst);
                return Err(error);
            }
        };
        outcome.reclaimed_turns = reclaimed.reclaimed_turns;
        outcome.reclaimed_rewind_rows = reclaimed.reclaimed_rows;
        outcome.pruned_blobs += reclaimed.pruned_blobs;
        outcome.kept_blobs += reclaimed.kept_blobs;
        outcome.pending |= reclaimed.pending;
        self.inner.pruning.store(false, Ordering::SeqCst);
        Ok(outcome)
    }

    /// Published events with `sequence >= from`, in order. Durable-but-unpublished
    /// rows are invisible here by construction.
    /// The `(profileId, epochId)` cache epochs of one conversation, rebuilt from its events
    /// (CACHE Task 2).
    ///
    /// Rebuilt, not stored: `pet_store::cache_epoch::rebuild` folds the `context_projection`
    /// records, so this reader cannot drift from the log it describes.
    pub fn cache_epochs(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Vec<crate::cache_epoch::CacheEpochRecord>, StoreError> {
        Ok(crate::cache_epoch::rebuild(
            &self.read_all_events(session_id, branch_id)?,
        ))
    }

    /// The last request's cache identity this conversation recorded, for a **restart** to
    /// compare its first request against.
    ///
    /// `None` is a fact — a log written before this record existed, or a conversation that never
    /// dispatched anything — and the caller must report "no baseline" instead of treating the
    /// absence as a clean prefix.
    pub fn latest_context_projection(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Option<crate::cache_epoch::StoredProjection>, StoreError> {
        Ok(crate::cache_epoch::latest_projection(
            &self.read_visible_events(session_id, branch_id, 1, u32::MAX)?,
        ))
    }

    pub fn read_events(
        &self,
        session_id: &str,
        branch_id: &str,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        self.read_events_from("events", session_id, branch_id, from, limit)
    }

    pub fn read_visible_events(
        &self,
        session_id: &str,
        branch_id: &str,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        self.read_events_from("visible_history_events", session_id, branch_id, from, limit)
    }

    pub fn read_current_history_events(
        &self,
        identity: &Identity,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        self.read_current_history_snapshot(identity, from, limit)
            .map(|snapshot| snapshot.0)
    }

    pub fn read_current_history_snapshot(
        &self,
        identity: &Identity,
        from: u64,
        limit: u32,
    ) -> Result<(Vec<EventEnvelope>, u64, u64, u64), StoreError> {
        let mut reader = self.reader()?;
        let snapshot = reader
            .transaction()
            .map_err(|error| classify_sqlite(&error))?;
        let high: u64 = snapshot.query_row(
            "SELECT COALESCE(MAX(sequence),0) FROM events WHERE session_id=?1 AND branch_id=?2 AND published_at IS NOT NULL",
            rusqlite::params![identity.session_id, identity.branch_id], |row| row.get(0),
        ).map_err(|error| classify_sqlite(&error))?;
        let (through, version) = history_memory::visible_history_coordinate(&snapshot, identity)?;
        let events = if Self::history_head(&snapshot, identity)?.as_deref()
            == Some(identity.branch_id.as_str())
        {
            Self::read_event_rows(
                &snapshot,
                "visible_history_events",
                &identity.session_id,
                &identity.branch_id,
                from.max(through.saturating_add(1)),
                limit,
            )?
        } else {
            Vec::new()
        };
        Ok((events, high, through, version))
    }

    fn read_events_from(
        &self,
        source: &'static str,
        session_id: &str,
        branch_id: &str,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        Self::read_event_rows(&*self.reader()?, source, session_id, branch_id, from, limit)
    }

    fn read_event_rows(
        reader: &rusqlite::Connection,
        source: &'static str,
        session_id: &str,
        branch_id: &str,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        let mut statement = reader
            .prepare(&format!(
                "SELECT envelope, row_digest, published_at FROM {source} \
                 WHERE session_id = ?1 AND branch_id = ?2 AND sequence >= ?3 \
                 AND published_at IS NOT NULL ORDER BY sequence LIMIT ?4",
            ))
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![session_id, branch_id, from as i64, limit],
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
        let mut events = Vec::with_capacity(rows.len());
        for (text, digest, published_at) in rows {
            events.push(recovery::decode_envelope(
                &text,
                &digest,
                published_at.as_deref(),
            )?);
        }
        Ok(events)
    }

    /// The last `limit` published events, in sequence order.
    ///
    /// `read_events` reads from a floor, which is the right shape for a resume
    /// cursor and the wrong one for context assembly: past `limit` events it
    /// returned the oldest ones and the newest user message never reached the
    /// model, so the turn answered something the user had already moved past. This
    /// selects the tail instead — the newest `limit` events, still ascending.
    pub fn read_recent_events(
        &self,
        session_id: &str,
        branch_id: &str,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM ( \
                   SELECT sequence, envelope, row_digest, published_at FROM events \
                   WHERE session_id = ?1 AND branch_id = ?2 AND published_at IS NOT NULL \
                   ORDER BY sequence DESC LIMIT ?3 \
                 ) ORDER BY sequence",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(rusqlite::params![session_id, branch_id, limit], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, Option<String>>(2)?,
                ))
            })
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        let mut events = Vec::with_capacity(rows.len());
        for (text, digest, published_at) in rows {
            events.push(recovery::decode_envelope(
                &text,
                &digest,
                published_at.as_deref(),
            )?);
        }
        Ok(events)
    }

    /// The newest published event of one category in the (session, branch) log.
    ///
    /// A long session pushes the record an assembly depends on out of any fixed
    /// recent-events window — the `context_compaction` that folded the first thousand
    /// records is older than the newest four thousand. Reading it by category and not
    /// by position is how the assembly finds the durable fact it inherited instead of
    /// inferring one from whichever records the window still held.
    pub fn read_latest_event_of_category(
        &self,
        session_id: &str,
        branch_id: &str,
        category: Category,
    ) -> Result<Option<EventEnvelope>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND category = ?3 \
                   AND published_at IS NOT NULL \
                 ORDER BY sequence DESC LIMIT 1",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![session_id, branch_id, recovery::category_name(category)],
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
        let mut events = Vec::with_capacity(rows.len());
        for (text, digest, published_at) in rows {
            events.push(recovery::decode_envelope(
                &text,
                &digest,
                published_at.as_deref(),
            )?);
        }
        Ok(events.into_iter().next())
    }

    pub fn read_published_turn_events(
        &self,
        identity: &Identity,
        turn_id: &str,
        category: Category,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events \
             WHERE session_id = ?1 AND branch_id = ?2 AND turn_id = ?3 \
             AND category = ?4 AND published_at IS NOT NULL ORDER BY sequence",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    identity.session_id,
                    identity.branch_id,
                    turn_id,
                    recovery::category_name(category)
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
            let (text, digest, published) = row.map_err(|error| classify_sqlite(&error))?;
            recovery::decode_envelope(&text, &digest, Some(&published))
        })
        .collect()
    }

    /// The newest published `turn_terminal` of one turn in the (session, branch) log.
    ///
    /// `turn_id = None` means the branch's newest terminal. The turn id is part of the
    /// key, not a filter applied afterwards: a caller asking about turn A must never be
    /// handed turn B's terminal because B happened to be newer.
    pub fn read_turn_terminal(
        &self,
        session_id: &str,
        branch_id: &str,
        turn_id: Option<&str>,
    ) -> Result<Option<EventEnvelope>, StoreError> {
        self.read_terminal_projection(session_id, branch_id, turn_id, true, Category::TurnTerminal)
    }

    pub fn durable_turn_terminal(
        &self,
        session_id: &str,
        branch_id: &str,
        turn_id: &str,
    ) -> Result<Option<EventEnvelope>, StoreError> {
        self.read_terminal_projection(
            session_id,
            branch_id,
            Some(turn_id),
            false,
            Category::TurnTerminal,
        )
    }

    pub fn durable_cancel_resolution(
        &self,
        identity: &Identity,
        turn_id: &str,
    ) -> Result<Option<EventEnvelope>, StoreError> {
        self.read_terminal_projection(
            &identity.session_id,
            &identity.branch_id,
            Some(turn_id),
            false,
            Category::CancelResolution,
        )
    }

    fn read_terminal_projection(
        &self,
        session_id: &str,
        branch_id: &str,
        turn_id: Option<&str>,
        published_only: bool,
        category: Category,
    ) -> Result<Option<EventEnvelope>, StoreError> {
        let reader = self.reader()?;
        let sql = if turn_id.is_some() {
            "SELECT envelope, row_digest, published_at FROM events WHERE session_id = ?1 AND branch_id = ?2 AND category = ?3 AND turn_id = ?4 AND (NOT ?5 OR published_at IS NOT NULL) ORDER BY sequence DESC LIMIT 1"
        } else {
            "SELECT envelope, row_digest, published_at FROM events WHERE session_id = ?1 AND branch_id = ?2 AND category = ?3 AND ?4 IS NULL AND (NOT ?5 OR published_at IS NOT NULL) ORDER BY sequence DESC LIMIT 1"
        };
        let mut statement = reader
            .prepare(sql)
            .map_err(|error| classify_sqlite(&error))?;
        let category = recovery::category_name(category);
        let rows = statement
            .query_map(
                rusqlite::params![session_id, branch_id, category, turn_id, published_only],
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
        let mut events = Vec::with_capacity(rows.len());
        for (text, digest, published_at) in rows {
            events.push(recovery::decode_envelope(
                &text,
                &digest,
                published_at.as_deref(),
            )?);
        }
        Ok(events.into_iter().next())
    }

    pub fn read_all_events(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Vec<EventEnvelope>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 ORDER BY sequence",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(rusqlite::params![session_id, branch_id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, Option<String>>(2)?,
                ))
            })
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        let mut events = Vec::with_capacity(rows.len());
        for (text, digest, published_at) in rows {
            events.push(recovery::decode_envelope(
                &text,
                &digest,
                published_at.as_deref(),
            )?);
        }
        Ok(events)
    }

    pub fn event_by_id(&self, event_id: &str) -> Result<Option<EventEnvelope>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare("SELECT envelope, row_digest, published_at FROM events WHERE event_id = ?1")
            .map_err(|error| classify_sqlite(&error))?;
        let mut rows = statement
            .query([event_id])
            .map_err(|error| classify_sqlite(&error))?;
        match rows.next().map_err(|error| classify_sqlite(&error))? {
            Some(row) => {
                let text: String = row.get(0).map_err(|error| classify_sqlite(&error))?;
                let digest: String = row.get(1).map_err(|error| classify_sqlite(&error))?;
                let published_at: Option<String> =
                    row.get(2).map_err(|error| classify_sqlite(&error))?;
                Ok(Some(recovery::decode_envelope(
                    &text,
                    &digest,
                    published_at.as_deref(),
                )?))
            }
            None => Ok(None),
        }
    }

    // -- history discovery -----------------------------------------------

    /// Every `(session, branch)` pair this profile wrote under one backend, in
    /// `(sessionId, branchId)` order, starting strictly after `after`.
    ///
    /// The listing is a keyset page, not an offset: `after` is the last pair the
    /// previous page returned, so a concurrent turn that appends rows cannot make
    /// a page repeat or skip an entry. The caller asks for `limit + 1` itself when
    /// it needs to know whether another page exists; this method returns at most
    /// `limit` rows.
    ///
    /// `events` has no `profile_id`/`backend_id` columns because a store file
    /// belongs to exactly one profile; the backend is read out of the stored
    /// envelope. That costs a scan of the events table, which is why the result
    /// is bounded.
    pub fn list_sessions(
        &self,
        profile_id: &str,
        backend_id: &str,
        after: Option<(&str, &str)>,
        limit: u32,
    ) -> Result<Vec<SessionSummaryRow>, StoreError> {
        if profile_id != self.profile_id() {
            return Err(StoreError::IllegalState(format!(
                "profile {profile_id} is not this store's profile"
            )));
        }
        if limit == 0 {
            return Err(StoreError::IllegalState(
                "list_sessions needs a non-zero limit".to_string(),
            ));
        }
        let after_session = after.map(|(session, _)| session);
        let after_branch = after.map(|(_, branch)| branch);
        // Parentheses matter: `?3 IS NULL OR (...)` must bind as one condition,
        // or an absent cursor would OR away the backend filter.
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT session_id, \
                        branch_id, \
                        MAX(recorded_at) AS updated_at, \
                        MAX(sequence) AS last_sequence, \
                        COALESCE(MAX(CASE WHEN published_at IS NOT NULL THEN sequence END), 0) \
                            AS last_published_sequence, \
                        COUNT(*) AS event_count, \
                        MAX(CASE WHEN category = 'turn_terminal' AND event_id IN \
                          (SELECT v.event_id FROM visible_history_events v WHERE v.event_id=events.event_id) \
                            THEN sequence END) AS terminal_sequence \
                 FROM events \
                 WHERE json_extract(envelope, '$.identity.profileId') = ?1 \
                   AND json_extract(envelope, '$.identity.backendId') = ?2 \
                   AND (?3 IS NULL OR session_id > ?3 OR (session_id = ?3 AND branch_id > ?4)) \
                   AND NOT EXISTS (SELECT 1 FROM history_boundaries b WHERE b.session_id=events.session_id \
                     AND b.profile_id=?1 AND b.backend_id=?2 AND b.deleted=1) \
                 GROUP BY session_id, branch_id \
                 ORDER BY session_id, branch_id \
                 LIMIT ?5",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    profile_id,
                    backend_id,
                    after_session,
                    after_branch,
                    limit as i64
                ],
                |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, String>(2)?,
                        row.get::<_, i64>(3)?,
                        row.get::<_, i64>(4)?,
                        row.get::<_, i64>(5)?,
                        row.get::<_, Option<i64>>(6)?,
                    ))
                },
            )
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        let mut sessions = Vec::with_capacity(rows.len());
        for (
            session_id,
            branch_id,
            updated_at,
            last_sequence,
            last_published_sequence,
            event_count,
            terminal_sequence,
        ) in rows
        {
            // One extra lookup per listed branch, only when that branch has a
            // terminal. The aggregate above can return the terminal's sequence
            // but not its payload, and reading the payload through the row digest
            // check is what keeps a tampered row out of a listing.
            let terminal = match terminal_sequence {
                Some(sequence) => self.terminal_of(&reader, &session_id, &branch_id, sequence)?,
                None => None,
            };
            sessions.push(SessionSummaryRow {
                session_id,
                branch_id,
                updated_at,
                last_sequence: last_sequence.max(0) as u64,
                last_published_sequence: last_published_sequence.max(0) as u64,
                event_count: event_count.max(0) as u64,
                terminal,
            });
        }
        Ok(sessions)
    }

    fn terminal_of(
        &self,
        reader: &Connection,
        session_id: &str,
        branch_id: &str,
        sequence: i64,
    ) -> Result<Option<SessionTerminalRow>, StoreError> {
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND sequence = ?3",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let mut rows = statement
            .query(rusqlite::params![session_id, branch_id, sequence])
            .map_err(|error| classify_sqlite(&error))?;
        let Some(row) = rows.next().map_err(|error| classify_sqlite(&error))? else {
            return Ok(None);
        };
        let text: String = row.get(0).map_err(|error| classify_sqlite(&error))?;
        let digest: String = row.get(1).map_err(|error| classify_sqlite(&error))?;
        let published_at: Option<String> = row.get(2).map_err(|error| classify_sqlite(&error))?;
        let event = recovery::decode_envelope(&text, &digest, published_at.as_deref())?;
        let turn_id = event.payload["turnId"]
            .as_str()
            .ok_or_else(|| {
                StoreError::IllegalState(format!(
                    "turn_terminal {sequence} of {session_id}/{branch_id} has no turnId"
                ))
            })?
            .to_string();
        // Round-tripping through the enum keeps the listed vocabulary identical to
        // the one the kernel validates, so a listing can never invent a state.
        let state: TerminalState = serde_json::from_value(event.payload["terminalState"].clone())
            .map_err(|_| {
            StoreError::IllegalState(format!(
                "turn_terminal {sequence} of {session_id}/{branch_id} has an unknown state"
            ))
        })?;
        let terminal_state = serde_json::to_value(state)
            .ok()
            .and_then(|value| value.as_str().map(str::to_string))
            .unwrap_or_default();
        Ok(Some(SessionTerminalRow {
            turn_id,
            terminal_state,
            recorded_at: event.recorded_at,
        }))
    }

    /// Whether any event of this profile carries a content reference to `digest`.
    ///
    /// This is the reference rule `blob.read` rests on, which is what keeps a
    /// content-address read from becoming a way to read arbitrary files: without a
    /// reference in the log, the digest is not this profile's content. The read
    /// itself goes through [`Store::read_referenced_blob`], which holds a lease so
    /// this answer and the bytes it authorises cannot be separated by retention.
    ///
    /// A payload counts as a reference only when an object holds both `digest`
    /// equal to the address and the matching `blobId` — a payload that merely
    /// mentions the same hash for another purpose is not a reference.
    pub fn blob_is_referenced(&self, profile_id: &str, digest: &str) -> Result<bool, StoreError> {
        if profile_id != self.profile_id() {
            return Err(StoreError::IllegalState(format!(
                "profile {profile_id} is not this store's profile"
            )));
        }
        if !is_digest(digest) {
            return Err(StoreError::IllegalState(format!(
                "not a sha256 digest: {digest:?}"
            )));
        }
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT envelope, row_digest, published_at FROM events \
                 WHERE instr(envelope, ?1) > 0 LIMIT ?2",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![digest, MAX_REFERENCE_SCAN_ROWS as i64],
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
        for (text, row_digest, published_at) in &rows {
            let event = recovery::decode_envelope(text, row_digest, published_at.as_deref())?;
            if event.identity.profile_id == profile_id
                && payload_references_digest(&event.payload, digest)
            {
                return Ok(true);
            }
        }
        if rewind::references(&reader, digest)? {
            return Ok(true);
        }
        if rows.len() >= MAX_REFERENCE_SCAN_ROWS {
            // Answering "no reference" after a truncated scan would be a made-up
            // negative, and a made-up negative here is a false refusal of real
            // content.
            return Err(StoreError::IllegalState(format!(
                "reference scan for {digest} hit the {MAX_REFERENCE_SCAN_ROWS}-row bound"
            )));
        }
        Ok(false)
    }

    pub fn rewind_prepare(
        &self,
        identity: Identity,
        document: Value,
        blobs: Vec<Vec<u8>>,
    ) -> Result<(), StoreError> {
        let mut leases = Vec::new();
        for bytes in &blobs {
            leases.push(self.begin_blob_read(&pet_kernel::canonical::sha256_digest(bytes))?);
            self.put_blob(bytes)?;
        }
        self.rewind_save(identity, document, true)
    }

    pub fn rewind_save(
        &self,
        identity: Identity,
        document: Value,
        prepare: bool,
    ) -> Result<(), StoreError> {
        if identity.profile_id != self.profile_id() {
            return Err(StoreError::IllegalState("rewind profile mismatch".into()));
        }
        self.inner
            .writer
            .run(move |connection| rewind::save(connection, &identity, &document, prepare))
    }

    pub fn rewind_read(&self, identity: &Identity, turn: &str) -> Result<Vec<Value>, StoreError> {
        if identity.profile_id != self.profile_id() {
            return Err(StoreError::IllegalState("rewind profile mismatch".into()));
        }
        let reader = self.reader()?;
        rewind::read(&reader, identity, turn)
    }

    /// What the ledger says about one turn: its rows, the turn's own terminal facts,
    /// the expiry marker and the operations still open on it.
    ///
    /// Scoped to the caller's `(profile, session, branch)`: another session's turn is
    /// simply not found, so an expiry marker can never leak across sessions.
    pub fn rewind_facts(&self, identity: &Identity, turn: &str) -> Result<RewindFacts, StoreError> {
        if identity.profile_id != self.profile_id() {
            return Err(StoreError::IllegalState("rewind profile mismatch".into()));
        }
        let reader = self.reader()?;
        rewind::facts(&reader, identity, turn)
    }

    /// One bounded reclamation pass under the declared window.
    pub fn rewind_reclaim(&self) -> Result<RewindReclaimOutcome, StoreError> {
        self.rewind_reclaim_at(pet_kernel::time::now_epoch_millis())
    }

    /// The same pass with an injected clock.
    ///
    /// Two physical phases, in this order: the transaction that writes the expiry
    /// marker, deletes the rows and records the digests it owes; then, only after it
    /// commits, the bytes. A pass that cannot probe a reference keeps the bytes and
    /// leaves them queued instead of guessing.
    pub fn rewind_reclaim_at(&self, now_millis: u128) -> Result<RewindReclaimOutcome, StoreError> {
        let mut outcome = self.rewind_reclaim_commit_at(now_millis)?;
        if outcome.reclaimed_turns == 0 && self.rewind_pending_blobs()?.is_empty() {
            return Ok(outcome);
        }
        failpoint::hit(failpoint::RETENTION_AFTER_COMMIT_BEFORE_BLOB_GC);
        let (pruned, kept) = self.rewind_collect_pending_blobs()?;
        outcome.pruned_blobs += pruned;
        outcome.kept_blobs += kept;
        Ok(outcome)
    }

    /// The committed half of a pass: marker, rows and owed digests in one transaction.
    ///
    /// Public because it is the crash window itself — a process killed between this
    /// and the byte collection must be restartable, and that is only checkable if the
    /// boundary is callable.
    pub fn rewind_reclaim_commit_at(
        &self,
        now_millis: u128,
    ) -> Result<RewindReclaimOutcome, StoreError> {
        let Some(policy) = self.inner.options.retention else {
            // No declared window: nothing is eligible, and copies are not removed on
            // a guess.
            return Ok(RewindReclaimOutcome::default());
        };
        let pass = self.inner.writer.run(move |connection| {
            rewind::reclaim(connection, policy.max_age_seconds, now_millis)
        })?;
        Ok(pass.into())
    }

    /// The digests whose bytes a committed pass still owes.
    pub fn rewind_pending_blobs(&self) -> Result<Vec<String>, StoreError> {
        let reader = self.reader()?;
        rewind::pending_blobs(&reader, rewind::RECLAIM_BLOBS_PER_PASS)
    }

    /// Removes the bytes a committed pass owes, then drops those queue entries.
    ///
    /// Runs under the same collection leases `Store::prune` uses, so a read already
    /// inside `blob.read` wins the ordering, and a digest a surviving record still
    /// references is kept.
    pub fn rewind_collect_pending_blobs(&self) -> Result<(u64, u64), StoreError> {
        let digests = self.rewind_pending_blobs()?;
        let mut pruned = 0u64;
        let mut kept = 0u64;
        let mut settled: Vec<String> = Vec::new();
        for digest in digests {
            let Ok(_lease) = self.begin_blob_collect(&digest) else {
                // An unusable digest cannot be probed, so its bytes stay queued.
                kept += 1;
                continue;
            };
            failpoint::hit(failpoint::RETENTION_BEFORE_BLOB_REMOVE);
            match self.blob_is_referenced(self.profile_id(), &digest) {
                Ok(false) => match self.inner.blobs.remove(&digest) {
                    Ok(true) => {
                        pruned += 1;
                        settled.push(digest);
                    }
                    Ok(false) => {
                        kept += 1;
                        settled.push(digest);
                    }
                    // A failed delete stays queued: the next pass retries it.
                    Err(_) => kept += 1,
                },
                Ok(true) => {
                    kept += 1;
                    settled.push(digest);
                }
                // The probe could not answer: keep the bytes and the queue entry.
                Err(_) => kept += 1,
            }
        }
        if !settled.is_empty() {
            self.inner
                .writer
                .run(move |connection| rewind::clear_pending(connection, &settled))?;
        }
        Ok((pruned, kept))
    }

    // -- one-shot legacy import -------------------------------------------

    /// Imports a migration bundle in a single transaction.
    ///
    /// The whole batch commits or nothing does. Events are then published as a
    /// separate step, so no subscriber can observe a half-imported bundle. A
    /// second import of the same `bundleId` is a no-op that writes nothing and
    /// consumes no sequence.
    pub fn import_bundle(&self, batch: ImportBatch) -> Result<ImportOutcome, StoreError> {
        let bundle_id = batch.bundle_id.clone();
        let checkpoint = self.inner.options.checkpoint_after_publish;
        let outcome = self.inner.writer.run(move |connection| {
            let counter: i64 = connection
                .query_row(
                    "SELECT value FROM meta WHERE key = 'tx_counter'",
                    [],
                    |row| row.get::<_, String>(0),
                )
                .map_err(|error| classify_sqlite(&error))?
                .parse()
                .map_err(|_| {
                    StoreError::IllegalState("tx_counter is not an integer".to_string())
                })?;
            let (mut outcome, _counter, _) = import::run_import(connection, batch, counter)?;
            if outcome.already_imported {
                return Ok(outcome);
            }
            // Publish exactly the rows this import wrote, per branch.
            for range in outcome.sequences.clone() {
                let published = publish_rows(
                    connection,
                    &range.session_id,
                    &range.branch_id,
                    range.last_sequence,
                )?;
                outcome.events.extend(published);
            }
            Ok(outcome)
        })?;
        if checkpoint && !outcome.events.is_empty() {
            let _ = self.inner.writer.run(|connection| {
                connection
                    .execute_batch("PRAGMA wal_checkpoint(PASSIVE);")
                    .map_err(|error| classify_sqlite(&error))?;
                Ok(())
            });
        }
        let _ = bundle_id;
        Ok(outcome)
    }

    pub fn imported_bundle(&self, bundle_id: &str) -> Result<Option<ImportBundleRow>, StoreError> {
        let reader = self.reader()?;
        import::bundle_row(&reader, bundle_id)
    }

    pub fn imported_records(&self, bundle_id: &str) -> Result<Vec<ImportRecordRow>, StoreError> {
        let reader = self.reader()?;
        import::records(&reader, bundle_id)
    }

    /// The `(record, wire) -> event` map: this is the durable provenance link
    /// between a bundle record and the history rows it produced.
    pub fn imported_event_map(&self, bundle_id: &str) -> Result<Vec<ImportEventRow>, StoreError> {
        let reader = self.reader()?;
        import::event_map(&reader, bundle_id)
    }

    // -- operation and turn state ----------------------------------------

    pub fn set_operation_state(
        &self,
        identity: &Identity,
        operation_id: &str,
        state: OperationState,
        detail: Option<String>,
    ) -> Result<(), StoreError> {
        let operation_id = operation_id.to_string();
        let session_id = identity.session_id.clone();
        let branch_id = identity.branch_id.clone();
        let turn_id = identity.turn_id.clone().unwrap_or_default();
        let state = operation_state_name(state).to_string();
        let now = now_rfc3339_millis();
        self.inner.writer.run(move |connection| {
            connection
                .execute(
                    "INSERT INTO operations (operation_id, session_id, branch_id, turn_id, state, \
                     updated_at, detail) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7) \
                     ON CONFLICT(operation_id) DO UPDATE SET state = ?5, updated_at = ?6, \
                     detail = ?7",
                    rusqlite::params![
                        operation_id,
                        session_id,
                        branch_id,
                        turn_id,
                        state,
                        now,
                        detail
                    ],
                )
                .map_err(|error| classify_sqlite(&error))?;
            Ok(())
        })
    }

    pub fn operation(&self, operation_id: &str) -> Result<Option<OperationRow>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT operation_id, session_id, branch_id, turn_id, state, updated_at \
                 FROM operations WHERE operation_id = ?1",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let mut rows = statement
            .query([operation_id])
            .map_err(|error| classify_sqlite(&error))?;
        match rows.next().map_err(|error| classify_sqlite(&error))? {
            Some(row) => Ok(Some(OperationRow {
                operation_id: row.get(0).map_err(|error| classify_sqlite(&error))?,
                session_id: row.get(1).map_err(|error| classify_sqlite(&error))?,
                branch_id: row.get(2).map_err(|error| classify_sqlite(&error))?,
                turn_id: row.get(3).map_err(|error| classify_sqlite(&error))?,
                state: parse_operation_state(
                    &row.get::<_, String>(4)
                        .map_err(|error| classify_sqlite(&error))?,
                )?,
                updated_at: row.get(5).map_err(|error| classify_sqlite(&error))?,
            })),
            None => Ok(None),
        }
    }

    pub fn operations_for_turn(&self, turn_id: &str) -> Result<Vec<OperationRow>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT operation_id, session_id, branch_id, turn_id, state, updated_at \
                 FROM operations WHERE turn_id = ?1 ORDER BY operation_id",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map([turn_id], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, String>(5)?,
                ))
            })
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        let mut out = Vec::with_capacity(rows.len());
        for (operation_id, session_id, branch_id, turn_id, state, updated_at) in rows {
            out.push(OperationRow {
                operation_id,
                session_id,
                branch_id,
                turn_id,
                state: parse_operation_state(&state)?,
                updated_at,
            });
        }
        Ok(out)
    }

    pub fn record_turn_start(
        &self,
        identity: &Identity,
        turn_id: &str,
        submission_id: Option<&str>,
    ) -> Result<(), StoreError> {
        let turn_id = turn_id.to_string();
        let session_id = identity.session_id.clone();
        let branch_id = identity.branch_id.clone();
        let submission_id = submission_id.map(str::to_string);
        let now = now_rfc3339_millis();
        self.inner
            .writer
            .run_retrying("record_turn_start", move |connection| {
                connection
                .execute(
                    "INSERT INTO turns (turn_id, session_id, branch_id, submission_id, started_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5) ON CONFLICT(turn_id) DO NOTHING",
                    rusqlite::params![turn_id, session_id, branch_id, submission_id, now],
                )
                .map_err(|error| classify_sqlite(&error))?;
                Ok(())
            })
    }

    pub fn record_turn_terminal(
        &self,
        turn_id: &str,
        terminal_state: &str,
        terminal_event_id: &str,
    ) -> Result<(), StoreError> {
        let turn_id = turn_id.to_string();
        let terminal_state = terminal_state.to_string();
        let terminal_event_id = terminal_event_id.to_string();
        let now = now_rfc3339_millis();
        self.inner.writer.run_retrying("record_turn_terminal", move |connection| {
            connection
                .execute(
                    "UPDATE turns SET terminal_state = ?1, terminal_event_id = ?2, terminal_at = ?3 \
                     WHERE turn_id = ?4",
                    rusqlite::params![terminal_state, terminal_event_id, now, turn_id],
                )
                .map_err(|error| classify_sqlite(&error))?;
            Ok(())
        })
    }

    pub fn turn(&self, turn_id: &str) -> Result<Option<TurnRow>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT turn_id, session_id, branch_id, submission_id, started_at, \
                 terminal_state, terminal_event_id, terminal_at FROM turns WHERE turn_id = ?1",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let mut rows = statement
            .query([turn_id])
            .map_err(|error| classify_sqlite(&error))?;
        match rows.next().map_err(|error| classify_sqlite(&error))? {
            Some(row) => Ok(Some(TurnRow {
                turn_id: row.get(0).map_err(|error| classify_sqlite(&error))?,
                session_id: row.get(1).map_err(|error| classify_sqlite(&error))?,
                branch_id: row.get(2).map_err(|error| classify_sqlite(&error))?,
                submission_id: row.get(3).map_err(|error| classify_sqlite(&error))?,
                started_at: row.get(4).map_err(|error| classify_sqlite(&error))?,
                terminal_state: row.get(5).map_err(|error| classify_sqlite(&error))?,
                terminal_event_id: row.get(6).map_err(|error| classify_sqlite(&error))?,
                terminal_at: row.get(7).map_err(|error| classify_sqlite(&error))?,
            })),
            None => Ok(None),
        }
    }

    pub fn unterminated_turns(&self) -> Result<Vec<TurnRow>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT turn_id, session_id, branch_id, submission_id, started_at, \
                 terminal_state, terminal_event_id, terminal_at FROM turns \
                 WHERE terminal_state IS NULL ORDER BY started_at",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map([], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, Option<String>>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, Option<String>>(5)?,
                    row.get::<_, Option<String>>(6)?,
                    row.get::<_, Option<String>>(7)?,
                ))
            })
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        Ok(rows
            .into_iter()
            .map(
                |(
                    turn_id,
                    session_id,
                    branch_id,
                    submission_id,
                    started_at,
                    terminal_state,
                    terminal_event_id,
                    terminal_at,
                )| {
                    TurnRow {
                        turn_id,
                        session_id,
                        branch_id,
                        submission_id,
                        started_at,
                        terminal_state,
                        terminal_event_id,
                        terminal_at,
                    }
                },
            )
            .collect())
    }

    pub fn audit(&self, kind: &str, detail: Value) -> Result<(), StoreError> {
        let kind = kind.to_string();
        self.inner
            .writer
            .run(move |connection| recovery::record_audit(connection, &kind, &detail))
    }

    pub fn record_turn_settlement_failure(
        &self,
        identity: &Identity,
        error: &str,
    ) -> Result<(), StoreError> {
        let scope = settlement_failure_scope(identity);
        let detail = serde_json::json!({"scope": scope, "originalFailure": error}).to_string();
        let at = now_rfc3339_millis();
        self.inner
            .writer
            .run_retrying("record_turn_settlement_failure", move |connection| {
                connection
                    .execute(
                        "INSERT INTO recovery_audit (at, kind, detail) \
                 SELECT ?1, 'turn_settlement_failure', ?2 WHERE NOT EXISTS (\
                     SELECT 1 FROM recovery_audit WHERE kind = 'turn_settlement_failure' \
                     AND json_extract(detail, '$.scope') = ?3)",
                        rusqlite::params![at, detail, scope],
                    )
                    .map_err(|error| classify_sqlite(&error))?;
                Ok(())
            })
    }

    pub fn turn_settlement_failure(
        &self,
        identity: &Identity,
    ) -> Result<Option<String>, StoreError> {
        use rusqlite::OptionalExtension;
        let reader = self.reader()?;
        reader
            .query_row(
                "SELECT json_extract(detail, '$.originalFailure') FROM recovery_audit \
             WHERE kind = 'turn_settlement_failure' AND json_extract(detail, '$.scope') = ?1 \
             ORDER BY audit_id LIMIT 1",
                [settlement_failure_scope(identity)],
                |row| row.get(0),
            )
            .optional()
            .map_err(|error| classify_sqlite(&error))
    }

    pub fn audit_log(&self, limit: u32) -> Result<Vec<AuditEntry>, StoreError> {
        let reader = self.reader()?;
        recovery::read_audit(&reader, limit)
    }

    pub fn task_budget_audit(&self, turn_id: &str) -> Result<Option<Value>, StoreError> {
        let reader = self.reader()?;
        let mut stmt = reader.prepare(
            "SELECT detail FROM recovery_audit WHERE kind = 'task_budget' AND json_extract(detail, '$.turnId') = ?1 ORDER BY audit_id DESC LIMIT 1",
        ).map_err(|error| classify_sqlite(&error))?;
        let mut rows = stmt
            .query([turn_id])
            .map_err(|error| classify_sqlite(&error))?;
        let Some(row) = rows.next().map_err(|error| classify_sqlite(&error))? else {
            return Ok(None);
        };
        let detail: String = row.get(0).map_err(|error| classify_sqlite(&error))?;
        serde_json::from_str(&detail)
            .map(Some)
            .map_err(|error| StoreError::Io(error.to_string()))
    }

    pub fn journal_mode(&self) -> Result<String, StoreError> {
        let reader = self.reader()?;
        reader
            .query_row("PRAGMA journal_mode", [], |row| row.get::<_, String>(0))
            .map_err(|error| classify_sqlite(&error))
    }

    pub fn synchronous(&self) -> Result<String, StoreError> {
        let reader = self.reader()?;
        reader
            .query_row("PRAGMA synchronous", [], |row| row.get::<_, i64>(0))
            .map(|value| match value {
                0 => "OFF".to_string(),
                1 => "NORMAL".to_string(),
                2 => "FULL".to_string(),
                3 => "EXTRA".to_string(),
                other => other.to_string(),
            })
            .map_err(|error| classify_sqlite(&error))
    }

    pub fn format_version(&self) -> i64 {
        self.inner.report.format_version
    }

    // -- configuration documents -----------------------------------------

    /// The committed document for one namespace, or `None` when it was never
    /// written. An unreadable stored document is an error, never `None`: a
    /// settings file that cannot be parsed must not read as "not configured".
    pub fn config_get(&self, namespace: &str) -> Result<Option<ConfigDocumentRow>, StoreError> {
        let reader = self.reader()?;
        config::read_document(&reader, namespace)
    }

    /// One committed save, looked up by the id the caller chose.
    ///
    /// This is the "the receipt was lost, ask again" read: it answers with the
    /// recorded outcome without touching the document.
    pub fn config_mutation(
        &self,
        mutation_id: &str,
    ) -> Result<Option<ConfigMutationRow>, StoreError> {
        let reader = self.reader()?;
        config::read_mutation(&reader, mutation_id)
    }

    /// Every namespace the profile has committed, ordered by name.
    pub fn config_namespaces(&self) -> Result<Vec<String>, StoreError> {
        let reader = self.reader()?;
        let mut statement = reader
            .prepare("SELECT namespace FROM config_documents ORDER BY namespace")
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map([], |row| row.get::<_, String>(0))
            .map_err(|error| classify_sqlite(&error))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|error| classify_sqlite(&error))
    }

    /// One save: compare-and-swap plus the idempotency ledger, in one transaction
    /// on the single writer thread.
    pub fn config_patch(
        &self,
        request: ConfigPatchRequest,
    ) -> Result<ConfigPatchOutcome, StoreError> {
        self.inner
            .writer
            .run(move |connection| config::apply(connection, request))
    }

    // -- memory ------------------------------------------------------------
    //
    // Memory is a fact domain of its own (design §15.2/§16.2): it outlives every
    // turn, so it is neither an event nor subject to the event retention window.
    // What it does share is the only thing that matters for correctness — these
    // writes go onto the same single writer thread, one transaction each, so there
    // is exactly one memory writer per profile and no second SQLite connection.

    /// One mutation (remember / revise / archive / restore / forget / purge), in one
    /// transaction on the single writer.
    pub fn memory_mutate(
        &self,
        request: MemoryMutation,
    ) -> Result<MemoryMutationOutcome, StoreError> {
        self.inner
            .writer
            .run(move |connection| memory::apply_mutation(connection, request))
    }

    pub fn memory_mutate_scheduled(
        &self,
        request: MemoryMutation,
        token: String,
        task: String,
    ) -> Result<MemoryMutationOutcome, StoreError> {
        self.inner.writer.run(move |connection| {
            memory::apply_mutation_with_binding(connection, request, Some((&token, &task)))
        })
    }

    pub fn bind_schedule_receipt(
        &self,
        token: String,
        origin: schedule_receipt::Origin,
        expires: String,
    ) -> Result<bool, StoreError> {
        self.bind_schedule_receipt_with_text(token, origin, expires, None)
    }

    pub fn bind_schedule_receipt_with_text(
        &self,
        token: String,
        origin: schedule_receipt::Origin,
        expires: String,
        text: Option<String>,
    ) -> Result<bool, StoreError> {
        self.bind_schedule_receipt_with_lifecycle(token, origin, expires, text, false)
    }

    pub fn bind_schedule_receipt_with_lifecycle(
        &self,
        token: String,
        origin: schedule_receipt::Origin,
        expires: String,
        text: Option<String>,
        one_shot: bool,
    ) -> Result<bool, StoreError> {
        self.inner.writer.run(move |connection| {
            schedule_receipt::bind(connection, &token, origin, &expires, text, one_shot)
        })
    }

    pub fn record_schedule_cancel_dispatch(
        &self,
        identity: Identity,
        workspace: String,
        task: String,
        delivery: String,
    ) -> Result<bool, StoreError> {
        self.inner.writer.run(move |connection| {
            schedule_receipt::cancel_dispatch::record(
                connection, &identity, &workspace, &task, &delivery,
            )
        })
    }

    pub fn discard_schedule_cancel_dispatch(&self, proof: String) -> Result<(), StoreError> {
        self.inner
            .writer
            .run(move |connection| schedule_receipt::cancel_dispatch::discard(connection, &proof))
    }

    pub fn maintain_schedule_projection(&self) -> Result<schedule_receipt::Capacity, StoreError> {
        let blobs = self.inner.blobs.clone();
        self.inner
            .writer
            .run(move |connection| schedule_receipt::maintain(connection, &blobs))
    }

    pub fn publish_schedule_receipt(
        &self,
        token: String,
        receipt: schedule_receipt::Receipt,
    ) -> Result<&'static str, StoreError> {
        self.inner
            .writer
            .run(move |connection| schedule_receipt::publish(connection, &token, receipt))
    }

    pub fn memory_lookup_scheduled(&self, request: &MemoryMutation) -> Result<Value, StoreError> {
        let reader = self.reader()?;
        memory::lookup_scheduled(&reader, request)
    }

    /// The rows this query is allowed to see, bounded, with the truncation count.
    pub fn memory_query(&self, request: MemoryQuery) -> Result<MemoryQueryResult, StoreError> {
        self.memory_query_page(request, None)
    }

    /// One page of a query, continuing after `cursor` when one is given. The marker
    /// is bound to the filter set it was minted for; `MemoryCursor::decode` is the
    /// only way to produce one.
    pub fn memory_query_page(
        &self,
        request: MemoryQuery,
        cursor: Option<MemoryCursor>,
    ) -> Result<MemoryQueryResult, StoreError> {
        let reader = self.reader()?;
        memory::query_page(&reader, &request, cursor.as_ref())
    }

    /// One entry, or `None` when it does not exist *or belongs to another profile*:
    /// the two answers are the same on purpose, so a caller cannot probe for one.
    pub fn memory_read(
        &self,
        user_profile_id: &str,
        entry_id: &str,
    ) -> Result<Option<MemoryEntry>, StoreError> {
        let reader = self.reader()?;
        memory::read_entry(&reader, user_profile_id, entry_id)
    }

    /// How a row got here, newest first.
    pub fn memory_changes(
        &self,
        user_profile_id: &str,
        entry_id: &str,
    ) -> Result<Vec<MemoryChangeRow>, StoreError> {
        let reader = self.reader()?;
        memory::changes(&reader, user_profile_id, entry_id)
    }

    /// Mark workspace facts whose source file moved on (待复核). Nothing is rewritten.
    pub fn memory_observe_files(
        &self,
        user_profile_id: &str,
        observations: &[pet_kernel::memory::FileObservation],
    ) -> Result<FileObservationReport, StoreError> {
        let user = user_profile_id.to_string();
        let batch = observations.to_vec();
        self.inner
            .writer
            .run(move |connection| memory::observe_files(connection, &user, &batch))
    }

    /// One legacy import, in one transaction; idempotent by `batchId`.
    pub fn memory_import(
        &self,
        user_profile_id: &str,
        batch: MemoryImportBatch,
    ) -> Result<MemoryImportOutcome, StoreError> {
        let user = user_profile_id.to_string();
        self.inner
            .writer
            .run(move |connection| memory::apply_import(connection, &user, batch))
    }

    /// The import receipts this profile holds, newest first.
    pub fn memory_imports(
        &self,
        user_profile_id: &str,
    ) -> Result<Vec<MemoryImportRow>, StoreError> {
        let reader = self.reader()?;
        memory::imports(&reader, user_profile_id)
    }

    // -- tasks -------------------------------------------------------------
    //
    // Parent–child facts (design §16.3) are their own domain for the same reason memory is:
    // they outlive the turn, and the event retention window must not be able to prune a
    // child whose side effect state is unknown. Same single writer, one transaction each.

    /// Records a spawn. `false` means the task id was already taken, and no row was added.
    pub fn task_record_spawn(&self, row: TaskChildRow) -> Result<bool, StoreError> {
        self.inner
            .writer
            .run(move |connection| tasks::record_spawn(connection, &row))
    }

    /// Admits a new run of a **settled** child: `settled` → `running` and the generation +1, in
    /// one statement, guarded by `expected_generation`.
    ///
    /// `None` = nothing was admitted: the row was not in that state and generation any more, or it
    /// is a legacy row (`0`) whose earlier outcome has no generation to be told apart from a new
    /// run's. The caller reports both as a refused admission, never as success.
    pub fn task_begin_run(
        &self,
        task_id: &str,
        expected_generation: u64,
        at: &str,
    ) -> Result<Option<u64>, StoreError> {
        let task = task_id.to_string();
        let stamp = at.to_string();
        self.inner
            .writer
            .run(move |connection| tasks::begin_run(connection, &task, expected_generation, &stamp))
    }

    /// Admits a new run of a **settled** child into the queue: `settled` → `queued` and the
    /// generation +1, in one statement, guarded by `expected_generation`.
    ///
    /// `None` = nothing was admitted: the row was not `settled` at that generation any more, or
    /// it is a legacy row (`0`). The caller refuses the resume and changes nothing.
    pub fn task_begin_run_queued(
        &self,
        task_id: &str,
        expected_generation: u64,
        at: &str,
    ) -> Result<Option<u64>, StoreError> {
        let task = task_id.to_string();
        let stamp = at.to_string();
        self.inner.writer.run(move |connection| {
            tasks::begin_run_queued(connection, &task, expected_generation, &stamp)
        })
    }

    /// Moves a child's state only while the row is still that generation. `false` = the guard
    /// failed (somebody else moved the row), and nothing was written.
    pub fn task_set_state_at_generation(
        &self,
        task_id: &str,
        generation: u64,
        state: &str,
        at: &str,
    ) -> Result<bool, StoreError> {
        let task = task_id.to_string();
        let stamp = at.to_string();
        let state = state.to_string();
        self.inner.writer.run(move |connection| {
            tasks::set_state_at_generation(connection, &task, generation, &state, &stamp)
        })
    }

    /// The run a task's row describes (`None` = no row, `0` = a row from before generations).
    pub fn task_generation(&self, task_id: &str) -> Result<Option<u64>, StoreError> {
        let reader = self.reader()?;
        tasks::generation_of(&reader, task_id)
    }

    /// Every row a previous owner could have left unfinished, with the run it describes
    /// (`spawned`/`running`/`queued`). Recovery reads this; it never restarts anything.
    pub fn task_unsettled_runs(&self) -> Result<Vec<(TaskChildRow, u64)>, StoreError> {
        let reader = self.reader()?;
        tasks::unsettled_runs(&reader)
    }

    /// Settles one run: the terminal state and its result in one transaction, guarded by the
    /// run generation. A [`tasks::SettleOutcome::Conflict`] answer wrote **nothing**.
    pub fn task_settle_run(
        &self,
        task_id: &str,
        generation: u64,
        state: &str,
        row: TaskResultRow,
        at: &str,
    ) -> Result<tasks::SettleOutcome, StoreError> {
        let task = task_id.to_string();
        let state = state.to_string();
        let stamp = at.to_string();
        self.inner.writer.run(move |connection| {
            tasks::settle_run(connection, &task, generation, &state, &row, &stamp)
        })
    }

    /// Corrects the state of a run that already has its result (no result is written).
    /// `false` = the row was not in that run and state any more, so nothing changed.
    pub fn task_retire_run(
        &self,
        task_id: &str,
        generation: u64,
        state: &str,
        at: &str,
    ) -> Result<bool, StoreError> {
        let task = task_id.to_string();
        let state = state.to_string();
        let stamp = at.to_string();
        self.inner
            .writer
            .run(move |connection| tasks::retire_run(connection, &task, generation, &state, &stamp))
    }

    /// Announces that **this process** is really running `task_id`.
    ///
    /// Not durable and not a claim about the row: it is the one fact a recovery pass cannot read
    /// out of the database — "the child that row describes is alive right now, here". Two services
    /// sharing one store share the registry, so a second service's pass skips the first one's live
    /// children instead of settling them; a new process starts empty, which is what makes its pass
    /// settle the previous process' leftovers. Registering is deliberately cheap and idempotent: a
    /// missing registration would let a live child be called `unknown`, so the cost of a spare one
    /// is the safe direction and the record is dropped at settlement and at service teardown.
    pub fn task_live_register(&self, task_id: &str) {
        let mut live = self
            .inner
            .task_liveness
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        live.insert(task_id.to_string());
    }

    /// The child stopped being this process' live work.
    pub fn task_live_release(&self, task_id: &str) {
        let mut live = self
            .inner
            .task_liveness
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        live.remove(task_id);
    }

    /// The children this process holds as live, for a recovery pass to leave alone.
    pub fn task_live_ids(&self) -> Vec<String> {
        let live = self
            .inner
            .task_liveness
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        live.iter().cloned().collect()
    }

    /// Moves a child forward in its state machine (`spawned`/`running` → anything).
    pub fn task_set_state(&self, task_id: &str, state: &str, at: &str) -> Result<bool, StoreError> {
        let task = task_id.to_string();
        let stamp = at.to_string();
        let state = state.to_string();
        self.inner
            .writer
            .run(move |connection| tasks::set_state(connection, &task, &state, &stamp))
    }

    /// Records one result. `false` means this `(taskId, resultRevision)` was already
    /// delivered — the dedupe is the primary key, not a caller's memory.
    pub fn task_record_result(&self, row: TaskResultRow) -> Result<bool, StoreError> {
        self.inner
            .writer
            .run(move |connection| tasks::record_result(connection, &row))
    }

    /// Marks a result consumed by the parent. Idempotent; `false` when there was nothing
    /// left to mark (already consumed, or no such revision).
    pub fn task_mark_consumed(
        &self,
        task_id: &str,
        result_revision: u64,
        at: &str,
    ) -> Result<bool, StoreError> {
        let task = task_id.to_string();
        let stamp = at.to_string();
        self.inner
            .writer
            .run(move |connection| tasks::mark_consumed(connection, &task, result_revision, &stamp))
    }

    pub fn task_children(&self, parent_turn_id: &str) -> Result<Vec<TaskChildRow>, StoreError> {
        let reader = self.reader()?;
        tasks::children_of(&reader, parent_turn_id)
    }

    /// Children a previous process left running. Recovery reads this; it never restarts them.
    /// Gives a consumed claim back, so the result may be merged again. `false` when there was
    /// nothing left to give back; an error is the only answer that means "still consumed".
    pub fn task_unmark_consumed(
        &self,
        task_id: &str,
        result_revision: u64,
    ) -> Result<bool, StoreError> {
        let task = task_id.to_string();
        self.inner
            .writer
            .run(move |connection| tasks::unmark_consumed(connection, &task, result_revision))
    }

    pub fn task_unsettled(&self) -> Result<Vec<TaskChildRow>, StoreError> {
        let reader = self.reader()?;
        tasks::unsettled(&reader)
    }

    pub fn task_results(&self, parent_turn_id: &str) -> Result<Vec<TaskResultRow>, StoreError> {
        let reader = self.reader()?;
        tasks::results_of(&reader, parent_turn_id)
    }

    pub fn task_consumed(&self, parent_turn_id: &str) -> Result<Vec<(String, u64)>, StoreError> {
        let reader = self.reader()?;
        tasks::consumed_of(&reader, parent_turn_id)
    }

    /// Results of one parent that the parent model has **not** been shown yet (§16.3 T2).
    pub fn task_results_unaccepted(
        &self,
        parent_turn_id: &str,
    ) -> Result<Vec<TaskResultRow>, StoreError> {
        let reader = self.reader()?;
        tasks::unaccepted_of(&reader, parent_turn_id)
    }

    /// Unaccepted results of one **parent session/branch**, across turns (F3B C2).
    ///
    /// The turn-scoped [`Store::task_results_unaccepted`] cannot answer this: a child that was
    /// detached from an earlier turn wrote its result under *that* turn, so the next turn would
    /// never see it. Scoping by session/branch is the fix, and the join through `turns` keeps a
    /// sibling branch out.
    pub fn task_results_unaccepted_in_scope(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Vec<TaskResultRow>, StoreError> {
        let reader = self.reader()?;
        tasks::unaccepted_in_scope(&reader, session_id, branch_id)
    }

    /// Every result of one parent session/branch (what the goal's "new facts" digest reads).
    pub fn task_results_in_scope(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Vec<TaskResultRow>, StoreError> {
        let reader = self.reader()?;
        tasks::results_in_scope(&reader, session_id, branch_id)
    }

    /// Children of one parent session/branch (F3B C2 coordinate lines).
    pub fn task_scoped_children(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Vec<TaskChildRow>, StoreError> {
        let reader = self.reader()?;
        tasks::children_in_scope(&reader, session_id, branch_id)
    }

    /// Claims a whole merge batch, in one transaction (F3B C3).
    ///
    /// All entries or none: a half-claimed batch is a state no failure path can describe, and a
    /// residual claim from an earlier failed commit is adopted so the retry can take it over.
    pub fn claim_merge_results(
        &self,
        entries: &[tasks::MergeEntry],
        at: &str,
    ) -> Result<(), StoreError> {
        let entries = entries.to_vec();
        let at = at.to_string();
        self.inner
            .writer
            .run(move |connection| tasks::claim_merge_results(connection, &entries, &at))
    }

    /// Records the batch as merged — the durable success credential, in one transaction.
    pub fn commit_merge_results(
        &self,
        entries: &[tasks::MergeEntry],
        at: &str,
    ) -> Result<(), StoreError> {
        let entries = entries.to_vec();
        let at = at.to_string();
        self.inner
            .writer
            .run(move |connection| tasks::commit_merge_results(connection, &entries, &at))
    }

    /// Gives a failed batch back: its claims only, never a result that really was merged.
    pub fn release_merge_results(&self, entries: &[tasks::MergeEntry]) -> Result<(), StoreError> {
        let entries = entries.to_vec();
        self.inner
            .writer
            .run(move |connection| tasks::release_merge_results(connection, &entries))
    }

    /// Records that a request carrying this result was actually answered by the provider.
    pub fn task_mark_context_accepted(
        &self,
        task_id: &str,
        result_revision: u64,
        at: &str,
    ) -> Result<bool, StoreError> {
        let task_id = task_id.to_string();
        let at = at.to_string();
        self.inner.writer.run(move |connection| {
            tasks::mark_context_accepted(connection, &task_id, result_revision, &at)
        })
    }

    pub fn goal_read(&self, goal_id: &str) -> Result<Option<goals::GoalRow>, StoreError> {
        let reader = self.reader()?;
        goals::read(&reader, goal_id)
    }

    pub fn goal_list(&self, limit: u32) -> Result<Vec<goals::GoalRow>, StoreError> {
        let reader = self.reader()?;
        goals::list(&reader, limit)
    }

    pub fn goal_events(&self, goal_id: &str) -> Result<Vec<goals::GoalRow>, StoreError> {
        let reader = self.reader()?;
        goals::events(&reader, goal_id)
    }

    pub fn goal_list_for_workspace(
        &self,
        workspace_id: &str,
        limit: u32,
    ) -> Result<Vec<goals::GoalRow>, StoreError> {
        let reader = self.reader()?;
        goals::list_for_workspace(&reader, workspace_id, limit)
    }

    pub fn goal_save(
        &self,
        goal_id: &str,
        expected: Option<u64>,
        mutation: &str,
        document: Value,
    ) -> Result<bool, StoreError> {
        let id = goal_id.to_string();
        let mutation = mutation.to_string();
        self.inner
            .writer
            .run(move |connection| goals::save(connection, &id, expected, &mutation, document))
    }

    /// Admit a goal continuation and its turn in one transaction (see
    /// [`goals::save_with_turn_start`]). Returns `false` on a revision conflict; in that
    /// case neither the goal nor the turn was written.
    #[allow(clippy::too_many_arguments)]
    pub fn goal_admit(
        &self,
        goal_id: &str,
        expected: Option<u64>,
        mutation: &str,
        document: Value,
        turn_id: &str,
        session_id: &str,
        branch_id: &str,
        submission_id: Option<&str>,
        started_at: &str,
    ) -> Result<bool, StoreError> {
        let id = goal_id.to_string();
        let mutation = mutation.to_string();
        let turn_id = turn_id.to_string();
        let session_id = session_id.to_string();
        let branch_id = branch_id.to_string();
        let submission_id = submission_id.map(str::to_string);
        let started_at = started_at.to_string();
        self.inner.writer.run(move |connection| {
            goals::save_with_turn_start(
                connection,
                &id,
                expected,
                &mutation,
                document,
                goals::TurnStart {
                    turn_id: &turn_id,
                    session_id: &session_id,
                    branch_id: &branch_id,
                    submission_id: submission_id.as_deref(),
                    started_at: &started_at,
                },
            )
        })
    }

    fn reader(&self) -> Result<std::sync::MutexGuard<'_, Connection>, StoreError> {
        self.inner
            .reader
            .lock()
            .map_err(|_| StoreError::IllegalState("reader mutex poisoned".to_string()))
    }
}

fn settlement_failure_scope(identity: &Identity) -> String {
    serde_json::json!([identity.session_id, identity.branch_id, identity.turn_id]).to_string()
}

fn load_admission(
    connection: &Connection,
    key: &str,
) -> Result<Option<AdmissionRecord>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT profile_id, backend_id, session_id, branch_id, submission_id, payload_digest, \
             canonicalization_version, receipt_id, accepted_sequence, accepted_at, status, \
             admitted_event_id, admitted_at FROM acceptances WHERE dedup_key = ?1",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let mut rows = statement
        .query([key])
        .map_err(|error| classify_sqlite(&error))?;
    match rows.next().map_err(|error| classify_sqlite(&error))? {
        Some(row) => Ok(Some(AdmissionRecord {
            dedup_key: DedupKey {
                profile_id: row.get(0).map_err(|error| classify_sqlite(&error))?,
                backend_id: row.get(1).map_err(|error| classify_sqlite(&error))?,
                session_id: row.get(2).map_err(|error| classify_sqlite(&error))?,
                branch_id: row.get(3).map_err(|error| classify_sqlite(&error))?,
                submission_id: row.get(4).map_err(|error| classify_sqlite(&error))?,
            },
            payload_digest: row.get(5).map_err(|error| classify_sqlite(&error))?,
            canonicalization_version: row.get(6).map_err(|error| classify_sqlite(&error))?,
            receipt_id: row.get(7).map_err(|error| classify_sqlite(&error))?,
            accepted_sequence: row
                .get::<_, i64>(8)
                .map_err(|error| classify_sqlite(&error))? as u64,
            accepted_at: row.get(9).map_err(|error| classify_sqlite(&error))?,
            status: row.get(10).map_err(|error| classify_sqlite(&error))?,
            admitted_event_id: row.get(11).map_err(|error| classify_sqlite(&error))?,
            admitted_at: row.get(12).map_err(|error| classify_sqlite(&error))?,
        })),
        None => Ok(None),
    }
}

/// Receipt id for a dedup key.
///
/// A receipt is the persistence record of one submission *in one scope*, so its id
/// is derived from the whole key `(profile, backend, session, branch,
/// submissionId)`. Deriving it from the submission id alone makes the same
/// submission id in another session collide on the store's `UNIQUE(receipt_id)`,
/// which is a storage error for what is actually a legal, independent acceptance.
pub fn derive_receipt_id(dedup: &DedupKey) -> String {
    let mut scope = String::new();
    for part in [
        &dedup.profile_id,
        &dedup.backend_id,
        &dedup.session_id,
        &dedup.branch_id,
    ] {
        scope.push_str(part);
        scope.push(char::from(0x1f));
    }
    let scope_hash = &pet_kernel::canonical::sha256_hex(scope.as_bytes())[..8];
    let suffix = dedup
        .submission_id
        .split_once(':')
        .map(|(_, rest)| rest)
        .unwrap_or(&dedup.submission_id);
    let suffix: String = suffix.chars().take(160).collect();
    format!("receipt:{suffix}-{scope_hash}")
}

/// Reads the persisted epoch and returns the next one. The requested value is a
/// floor; a restart always gets at least `stored + 1`.
fn resolve_instance_epoch(path: &Path, requested: u64) -> u64 {
    let requested = requested.max(1);
    if !path.is_file() {
        return requested;
    }
    let Ok(connection) = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
    ) else {
        return requested;
    };
    let stored: Option<String> = connection
        .query_row(
            "SELECT value FROM meta WHERE key = 'instance_epoch'",
            [],
            |row| row.get(0),
        )
        .ok();
    match stored.and_then(|text| text.parse::<u64>().ok()) {
        Some(stored) => requested.max(stored.saturating_add(1)),
        None => requested,
    }
}

fn persist_instance_epoch(connection: &Connection, epoch: u64) -> Result<(), StoreError> {
    connection
        .execute(
            "INSERT INTO meta (key, value) VALUES ('instance_epoch', ?1) \
             ON CONFLICT(key) DO UPDATE SET value = ?1",
            [epoch.to_string()],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

/// Publishes every unpublished row of one branch up to `through` in its own
/// transaction, returning the published projections.
fn publish_rows(
    connection: &mut Connection,
    session_id: &str,
    branch_id: &str,
    through: u64,
) -> Result<Vec<EventEnvelope>, StoreError> {
    // See `append_events`: a deferred transaction's first write cannot use the busy
    // timeout at all, so the lock is taken at `BEGIN`.
    let transaction = connection
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| classify_sqlite(&error))?;
    let published_at = now_rfc3339_millis();
    let mut statement = transaction
        .prepare(
            "SELECT row_id, envelope, row_digest FROM events \
             WHERE session_id = ?1 AND branch_id = ?2 AND sequence <= ?3 \
             AND published_at IS NULL ORDER BY sequence",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(
            rusqlite::params![session_id, branch_id, through as i64],
            |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                ))
            },
        )
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    drop(statement);
    let mut published = Vec::with_capacity(rows.len());
    for (row_id, envelope_text, row_digest) in rows {
        transaction
            .execute(
                "UPDATE events SET published_at = ?1 WHERE row_id = ?2 AND published_at IS NULL",
                rusqlite::params![published_at, row_id],
            )
            .map_err(|error| classify_sqlite(&error))?;
        let envelope = recovery::decode_envelope(&envelope_text, &row_digest, Some(&published_at))?;
        published.push(envelope);
    }
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(published)
}

pub fn operation_state_name(state: OperationState) -> &'static str {
    match state {
        OperationState::None => "none",
        OperationState::Intent => "intent",
        OperationState::Authorized => "authorized",
        OperationState::Started => "started",
        OperationState::Observed => "observed",
        OperationState::Committed => "committed",
        OperationState::Unknown => "unknown",
        OperationState::Reconciled => "reconciled",
    }
}

pub fn parse_operation_state(text: &str) -> Result<OperationState, StoreError> {
    Ok(match text {
        "none" => OperationState::None,
        "intent" => OperationState::Intent,
        "authorized" => OperationState::Authorized,
        "started" => OperationState::Started,
        "observed" => OperationState::Observed,
        "committed" => OperationState::Committed,
        "unknown" => OperationState::Unknown,
        "reconciled" => OperationState::Reconciled,
        other => {
            return Err(StoreError::IllegalState(format!(
                "unknown operation state {other:?}"
            )));
        }
    })
}

fn open_connection(path: &Path) -> Result<Connection, StoreError> {
    Connection::open(path).map_err(|error| classify_sqlite(&error))
}

fn open_reader(path: &Path) -> Result<Connection, StoreError> {
    let connection = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|error| classify_sqlite(&error))?;
    connection
        .execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 5000;")
        .map_err(|error| classify_sqlite(&error))?;
    Ok(connection)
}

fn apply_pragmas(connection: &Connection, options: &StoreOptions) -> Result<(), StoreError> {
    // journal_mode is verified, not assumed: a silent fallback to DELETE would
    // break the durability promise the watermark claims.
    let mode: String = connection
        .query_row("PRAGMA journal_mode = WAL", [], |row| row.get(0))
        .map_err(|error| classify_sqlite(&error))?;
    if !mode.eq_ignore_ascii_case("wal") {
        return Err(StoreError::IllegalState(format!(
            "journal_mode is {mode:?}; WAL is required and falling back is not allowed"
        )));
    }
    connection
        .execute_batch(
            "PRAGMA synchronous = FULL; PRAGMA foreign_keys = ON; PRAGMA busy_timeout = 5000;",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let synchronous: i64 = connection
        .query_row("PRAGMA synchronous", [], |row| row.get(0))
        .map_err(|error| classify_sqlite(&error))?;
    if synchronous != 2 {
        return Err(StoreError::IllegalState(format!(
            "synchronous is {synchronous}, FULL (2) is required"
        )));
    }
    let _ = options;
    Ok(())
}

/// A read-only export used when a store refuses to open: intact rows come out,
/// the corrupt range is named, and nothing is repaired.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReadOnlyExport {
    pub records: Vec<EventEnvelope>,
    pub corrupt_rows: Vec<String>,
    pub corrupt_range: Option<String>,
}

pub fn export_read_only(root: &Path, limit: u32) -> Result<ReadOnlyExport, StoreError> {
    let path = db_path(root);
    let connection = open_reader(&path)?;
    let mut statement = connection
        .prepare(
            "SELECT sequence, published_at, envelope, row_digest FROM events ORDER BY row_id LIMIT ?1",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([limit], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    let mut records = Vec::new();
    let mut corrupt_rows = Vec::new();
    let mut corrupt_range: Option<String> = None;
    for (sequence, published_at, envelope, digest) in rows {
        match recovery::decode_envelope(&envelope, &digest, published_at.as_deref()) {
            Ok(event) => records.push(event),
            Err(_) => {
                corrupt_rows.push(format!("sequence:{sequence}"));
                if corrupt_range.is_none() {
                    corrupt_range = Some(format!("sequence:{sequence}.."));
                }
            }
        }
    }
    Ok(ReadOnlyExport {
        records,
        corrupt_rows,
        corrupt_range,
    })
}

/// Creates a store root with a fresh schema, without keeping a live store open.
/// Test and tooling helper; production paths use [`Store::open`].
pub fn initialize_store_root(root: &Path, profile_id: &str) -> Result<(), StoreError> {
    let options = StoreOptions::new(root, profile_id, "instance:init", 1);
    let store = Store::open(options)?;
    let mode = store.journal_mode()?;
    assert_eq!(mode.to_lowercase(), "wal");
    let version = store.format_version();
    assert_eq!(version, MIN_READER_VERSION);
    drop(store);
    let _ = (FORMAT_VERSION, MAX_READER_VERSION);
    Ok(())
}

pub fn is_published(event: &EventEnvelope) -> bool {
    event.watermark.stage == Stage::Published
}

/// How many rows a reference scan may read before it refuses to answer.
///
/// The prefilter is a substring match on the stored envelope, so this bounds a
/// scan that has to walk the log. Reaching it means the answer cannot be proved,
/// which is reported rather than guessed.
const MAX_REFERENCE_SCAN_ROWS: usize = 4096;

/// True when some object inside `value` is a content reference to `digest`.
///
/// A reference is an object carrying `digest` and the matching `blobId`; the two
/// must agree so a payload that repeats the same hash in an unrelated field (a
/// `verificationResultDigest`, a `payloadDigest`) is not mistaken for a reference.
fn payload_references_digest(value: &Value, digest: &str) -> bool {
    match value {
        Value::Object(map) => {
            let blob_id = map.get("blobId").and_then(Value::as_str);
            let referenced = map.get("digest").and_then(Value::as_str);
            if let (Some(blob_id), Some(referenced)) = (blob_id, referenced) {
                if referenced == digest && blob_id.strip_prefix("blob:") == Some(digest) {
                    return true;
                }
            }
            map.values()
                .any(|inner| payload_references_digest(inner, digest))
        }
        Value::Array(items) => items
            .iter()
            .any(|inner| payload_references_digest(inner, digest)),
        _ => false,
    }
}

/// Canonical form of a payload, exposed for callers that must not recompute it
/// differently (the RPC layer echoes it in receipts).
pub fn canonical_payload_text(payload: &Value) -> Result<String, StoreError> {
    canonicalize(payload).map_err(|error| StoreError::IllegalState(error.to_string()))
}

#[cfg(test)]
mod lock_reverify {
    use super::*;
    use std::time::{Duration, Instant};

    #[test]
    fn normal_path_once_and_retrying_dispatch_are_measured() {
        let root = std::env::temp_dir().join(format!(
            "pet-lock-dispatch-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let store = Store::open(StoreOptions::new(
            &root,
            "profile:dispatch",
            "instance:dispatch",
            1,
        ))
        .expect("open isolated store");
        let mut once = Vec::new();
        let mut retrying = Vec::new();
        for index in 0..400 {
            for is_retrying in [index % 2 == 0, index % 2 != 0] {
                let turn = format!("turn:dispatch-{index}-{is_retrying}");
                let write = move |connection: &mut Connection| {
                    connection
                        .execute(
                            "INSERT INTO turns (turn_id, session_id, branch_id, started_at) \
                         VALUES (?1, 'session:dispatch', 'branch:main', '2026-11-15T00:00:00Z')",
                            [&turn],
                        )
                        .map_err(|error| classify_sqlite(&error))?;
                    Ok(())
                };
                let started = Instant::now();
                if is_retrying {
                    store
                        .inner
                        .writer
                        .run_retrying("dispatch_measure", write)
                        .expect("retrying write");
                    retrying.push(started.elapsed());
                } else {
                    store.inner.writer.run(write).expect("one-shot write");
                    once.push(started.elapsed());
                }
            }
        }
        let count: i64 = store
            .reader()
            .expect("reader")
            .query_row("SELECT COUNT(*) FROM turns", [], |row| row.get(0))
            .expect("count durable rows");
        assert_eq!(count, 800);
        for (label, mut values) in [("once", once), ("retrying", retrying)] {
            let total: Duration = values.iter().sum();
            values.sort_unstable();
            println!(
                "DISPATCH_MEASURE mode={label} n={} total_us={} p50_us={} p99_us={}",
                values.len(),
                total.as_micros(),
                values[200].as_micros(),
                values[395].as_micros()
            );
        }
        drop(store);
        let _ = std::fs::remove_dir_all(&root);
    }
}
