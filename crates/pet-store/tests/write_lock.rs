//! A transient write lock must not be reported as a failed write.
//!
//! The store is a single writer (one writer thread, one write connection) and a
//! read-only reader, so its own connection set cannot take the WAL write lock away
//! from itself. `SQLITE_BUSY` on a write therefore means *another* connection held
//! the WAL write lock for at least `busy_timeout` (5 s, `lib.rs:2093`; the same
//! value rusqlite sets on every connection). D4.5 reproduced exactly that with an
//! external holder and measured the signature: a plain `BUSY` (primary 5, extended
//! 5) arriving after ~5 040 000 µs.
//!
//! Two properties are pinned here, and they are deliberately different facts:
//!
//! * a lock that is *released* within the turn's patience must not fail the write —
//!   the write waits it out through a bounded number of attempts;
//! * a lock that outlasts every attempt must surface as a **lock conflict**, not as
//!   a generic I/O error, because the caller's decision ("retry later" vs "the disk
//!   is broken") depends on telling those apart.

use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_store::{schema, NewEvent, Store, StoreOptions};
use serde_json::json;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-write-lock-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:lock",
        "instance:lock",
        1,
        "backend:local-harness",
        "session:lock",
        "branch:main",
    )
    .with_turn("turn:lock-1")
}

/// Takes the WAL write lock from a second connection and reports the moment it is
/// really held, so the caller cannot race the holder.
///
/// `BEGIN IMMEDIATE` on a WAL database takes the write lock at once and keeps it
/// until the transaction ends; that is what makes this a *held* lock rather than a
/// burst of contention.
fn hold_write_lock(database: PathBuf, hold: Duration) -> (Receiver<()>, JoinHandle<()>) {
    let (taken, taken_rx) = mpsc::channel();
    let handle = std::thread::spawn(move || {
        let connection = rusqlite::Connection::open(&database).expect("holder connection");
        connection
            .execute_batch("BEGIN IMMEDIATE")
            .expect("the holder takes the write lock");
        taken.send(()).expect("signal that the lock is held");
        std::thread::sleep(hold);
        connection
            .execute_batch("COMMIT")
            .expect("the holder releases the lock");
    });
    (taken_rx, handle)
}

/// Takes the WAL write lock and keeps it until the caller says the store has given up.
///
/// A fixed sleep cannot state "outlasts every attempt". The store spends three
/// `busy_timeout` waits — roughly 15.2 s — before it reports a conflict, so a 17 s sleep
/// left a 1.8 s margin: on a loaded machine the write could start late enough that its last
/// attempt landed *after* the holder released, and the test then reported a **successful
/// write** for a lock it had held throughout (observed once in the W11 sweep, with the same
/// code green on the retry). Releasing on demand makes the premise true by construction,
/// and drops the wall-clock wait.
fn hold_write_lock_until_released(
    database: PathBuf,
) -> (Receiver<()>, mpsc::Sender<()>, JoinHandle<()>) {
    let (taken, taken_rx) = mpsc::channel();
    let (release, release_rx) = mpsc::channel::<()>();
    let handle = std::thread::spawn(move || {
        let connection = rusqlite::Connection::open(&database).expect("holder connection");
        connection
            .execute_batch("BEGIN IMMEDIATE")
            .expect("the holder takes the write lock");
        taken.send(()).expect("signal that the lock is held");
        // The store's own bound is what ends the wait; this only has to be longer than it,
        // and to fail loudly instead of releasing the lock early on its own.
        release_rx
            .recv_timeout(Duration::from_secs(120))
            .expect("the test releases the lock before the holder's own deadline");
        connection
            .execute_batch("COMMIT")
            .expect("the holder releases the lock");
    });
    (taken_rx, release, handle)
}

/// One event with a payload the category schema accepts.
fn intent_event(identity: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        identity,
        json!({
            "submissionId": "submission:lock",
            "acceptanceReceiptRef": "receipt:lock",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

fn open_store(root: &PathBuf) -> Store {
    Store::open(StoreOptions::new(root, "profile:lock", "instance:lock", 1)).expect("store opens")
}

/// A lock the store can wait out is not a failed write.
///
/// The hold (6 s) is longer than one busy timeout (5 s) on purpose: that is the
/// window in which the old code gave up. The assertion is not "it was slow", it is
/// "it was written": the turn row exists afterwards.
#[test]
fn a_write_that_outlasts_one_busy_timeout_is_retried_and_lands() {
    let root = temp_root("retry");
    let store = open_store(&root);
    let database = schema::db_path(&root);
    let (taken, holder) = hold_write_lock(database, Duration::from_millis(6_000));
    taken
        .recv()
        .expect("the lock is held before the write starts");

    let started = Instant::now();
    let result = store.record_turn_start(&identity(), "turn:lock-1", None);
    let elapsed = started.elapsed();
    holder.join().expect("the holder finishes");

    assert!(
        result.is_ok(),
        "a lock held for 6 s was reported as a failed write after {elapsed:?}: {result:?}"
    );
    let row = store
        .turn("turn:lock-1")
        .expect("the turn row is readable")
        .expect("the write landed, so the row exists");
    assert_eq!(row.turn_id, "turn:lock-1");
    assert!(
        row.terminal_state.is_none(),
        "a start write must not invent a terminal state"
    );
}

/// A lock that outlasts every attempt is a lock conflict, named as such.
///
/// The holder keeps the lock until the write has already answered, so the premise ("the
/// lock outlasted every attempt") is what actually happened rather than a race against a
/// sleep. What the caller is told is the fact under test.
#[test]
fn a_lock_that_outlasts_every_attempt_is_reported_as_a_lock_conflict() {
    let root = temp_root("persistent");
    let store = open_store(&root);
    let database = schema::db_path(&root);
    let (taken, release, holder) = hold_write_lock_until_released(database);
    taken
        .recv()
        .expect("the lock is held before the write starts");

    let result = store.record_turn_start(&identity(), "turn:lock-2", None);
    // Still held here: the store gave up while the lock was provably someone else's.
    let error = result.expect_err("a lock held past every attempt must not be reported as a write");
    release.send(()).expect("release the holder");
    holder.join().expect("the holder finishes");
    assert_eq!(
        error.code(),
        "storage_busy",
        "a lock conflict needs its own machine code, got {:?} ({error})",
        error.code()
    );
}

/// A write that runs inside a transaction must wait for the lock, not fail on contact.
///
/// `append_events` opens a transaction, reads inside it, and only then writes. `BEGIN
/// DEFERRED` takes no lock, so the write is a read→write upgrade — and SQLite answers
/// that upgrade with `SQLITE_BUSY` **without invoking the busy handler**: measured at
/// 207 µs, against the 5 046 ms an autocommit write spends waiting (the test above). The
/// `busy_timeout` this store sets is therefore not in effect on the writes a turn
/// actually makes, which is how a lock held for a moment failed an event write outright.
#[test]
fn a_transactional_write_waits_out_a_held_lock_instead_of_failing_on_contact() {
    let root = temp_root("transaction");
    let store = open_store(&root);
    let identity = identity();
    let database = schema::db_path(&root);
    let (taken, holder) = hold_write_lock(database, Duration::from_millis(6_000));
    taken
        .recv()
        .expect("the lock is held before the write starts");

    let started = Instant::now();
    let result = store.append_events(vec![intent_event(&identity, "lock-txn")]);
    let elapsed = started.elapsed();
    holder.join().expect("the holder finishes");

    assert!(
        result.is_ok(),
        "a lock held for 6 s failed a transactional write after {elapsed:?}: {result:?}"
    );
    assert!(
        elapsed >= Duration::from_secs(4),
        "the write did not wait for the lock at all ({elapsed:?}): it failed on contact \
         instead of using the busy timeout"
    );
}

/// What the bounded retry costs the normal path — measured, not asserted from memory.
///
/// Two things changed for a write that never loses a lock: the batch in `append_events` is
/// cloned per attempt (a retry must start from the same events), and the writer thread
/// matches one enum instead of calling a boxed closure. Both are supposed to be noise
/// against a SQLite transaction, and this prints the ratio so the claim can be checked
/// rather than believed.
///
/// Ignored by default: it reports numbers instead of judging them, and it needs a quiet
/// machine to mean anything. Run it explicitly:
/// `cargo test -p pet-store --test write_lock -- --ignored --nocapture`
#[test]
#[ignore = "measurement: prints latencies, run explicitly"]
fn the_normal_write_path_is_measured() {
    fn percentile(values: &mut [Duration], fraction: f64) -> Duration {
        values.sort_unstable();
        let index = ((values.len() as f64 - 1.0) * fraction).round() as usize;
        values[index]
    }

    let root = temp_root("measure");
    let store = open_store(&root);
    let identity = identity();
    store
        .record_turn_start(&identity, "turn:measure", Some("submission:measure"))
        .expect("turn starts");

    let iterations = 200;
    let mut clones = Vec::with_capacity(iterations);
    let mut appends = Vec::with_capacity(iterations);
    let mut terminals = Vec::with_capacity(iterations);
    for index in 0..iterations {
        let batch = vec![intent_event(&identity, &format!("measure-{index}"))];
        let started = Instant::now();
        let copy = batch.clone();
        clones.push(started.elapsed());
        std::hint::black_box(&copy);

        let started = Instant::now();
        store.append_events(batch).expect("append");
        appends.push(started.elapsed());

        let started = Instant::now();
        store
            .record_turn_terminal("turn:measure", "completed", "event:measure-terminal")
            .expect("project");
        terminals.push(started.elapsed());
    }

    println!(
        "clone   p50 {:?} p99 {:?}\nappend p50 {:?} p99 {:?}\nproject p50 {:?} p99 {:?}",
        percentile(&mut clones, 0.50),
        percentile(&mut clones, 0.99),
        percentile(&mut appends, 0.50),
        percentile(&mut appends, 0.99),
        percentile(&mut terminals, 0.50),
        percentile(&mut terminals, 0.99),
    );

    let ratio =
        percentile(&mut clones, 0.50).as_secs_f64() / percentile(&mut appends, 0.50).as_secs_f64();
    assert!(
        ratio < 0.05,
        "the per-attempt copy has to stay under 5% of the transaction it guards, measured {:.2}%",
        ratio * 100.0
    );
    let _ = std::fs::remove_dir_all(&root);
}
