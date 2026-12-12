//! A lock-family failure must say **which** lock it was (D4.5-A8 §13), and must be
//! tellable apart from a medium failure (W7).
//!
//! One observed `sqlite: database is locked` in a 200-turn burst could not be reproduced
//! in nine concurrent copies and three full-workspace runs, and the message named no
//! code, no connection and no operation — so the next occurrence would have been just as
//! unreadable. `classify_sqlite` now carries the primary and extended SQLite result
//! codes for the 5/6 family (`BUSY`, `LOCKED`) and nothing else, because those four
//! facts (`BUSY`, `BUSY_SNAPSHOT`, `BUSY_RECOVERY`, `LOCKED`) have four different
//! explanations.
//!
//! The variant assertion below originally pinned the opposite of what it pins now: a lock
//! had to stay `StoreError::Sqlite`, "not reclassified into a new error kind behind
//! callers' backs". That pin was written when the only goal was a better *message*, and it
//! is now reversed on purpose, because a message is not enough for the caller that has to
//! act: `StoreError::Busy` is the only shape that lets the finalize path tell "another
//! connection is writing, try again" from "the medium failed, do not retry"
//! (`durability.md` §6.5). The reversal is narrower than it looks — the same text, the same
//! codes, one more bit — and H0-VERIFY §1.2 red 1 is what the missing bit cost: a lock
//! arrived as `storage_io_error`, the turn gave up, and `turns.terminal_state` stayed
//! `NULL` for the rest of the process's life.
//!
//! This file proves the diagnostic on a **real** contended database: two connections to
//! one file, one holding the write lock, the other with `busy_timeout = 0` so the
//! refusal is immediate and deterministic (no sleep, no retry, no timing bet).

use std::path::PathBuf;

use pet_store::{classify_sqlite, StoreError};
use rusqlite::Connection;

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-store-lock-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

/// A second writer's refusal names the primary code and the extended code.
#[test]
fn a_refused_write_names_the_result_codes_it_was_refused_with() {
    let dir = temp_dir("busy");
    let path = dir.join("lock.sqlite3");
    let holder = Connection::open(&path).expect("open holder");
    holder
        .execute_batch("PRAGMA journal_mode = WAL; CREATE TABLE t (v INTEGER);")
        .expect("schema");
    // Hold the write lock. `BEGIN IMMEDIATE` takes it now, not at the first write.
    holder.execute_batch("BEGIN IMMEDIATE;").expect("begin");

    let other = Connection::open(&path).expect("open other");
    other
        .execute_batch("PRAGMA busy_timeout = 0;")
        .expect("no busy timeout: the refusal must be immediate and deterministic");
    let error = other
        .execute("INSERT INTO t (v) VALUES (1)", [])
        .expect_err("the write lock is held by the other connection");
    let text = format!("{}", classify_sqlite(&error));
    assert!(
        text.contains("primary 5"),
        "SQLITE_BUSY must be named as such: {text}"
    );
    assert!(
        text.contains("extended 5"),
        "plain BUSY has extended code 5 — that is what distinguishes it from \
         BUSY_SNAPSHOT (517) and BUSY_RECOVERY (261): {text}"
    );
    assert!(
        text.contains("database is locked"),
        "the human half of the message is kept: {text}"
    );
    assert!(
        matches!(classify_sqlite(&error), StoreError::Busy(_)),
        "a lock is `Busy`: the caller's choice between \"wait and try again\" and \"the \
         medium failed\" depends on it, and a flattened `Sqlite` gives it none"
    );
    assert!(
        classify_sqlite(&error).is_lock_conflict(),
        "and it says so through the predicate the retry path reads"
    );
    assert_eq!(
        classify_sqlite(&error).code(),
        "storage_busy",
        "the machine code a client sees must name a lock, not a disk fault"
    );

    holder.execute_batch("ROLLBACK;").expect("release");
    let _ = std::fs::remove_dir_all(&dir);
}

/// Non-lock failures keep the message they always had.
#[test]
fn an_ordinary_failure_is_not_decorated() {
    let dir = temp_dir("syntax");
    let path = dir.join("lock.sqlite3");
    let connection = Connection::open(&path).expect("open");
    let error = connection
        .execute("NOT SQL", [])
        .expect_err("a syntax error is a syntax error");
    let text = format!("{}", classify_sqlite(&error));
    assert!(
        !text.contains("primary "),
        "only the lock family gains codes, so existing messages stay stable: {text}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}
