//! Deterministic seams for ordering tests and crash probes.
//!
//! A seam is a named point one thread can stop at so another can observe or kill the
//! process there. Three windows in this harness only exist *between* statements and cannot
//! be reached by sleeping or by volume:
//!
//! * on the read side, between "the reference check said yes" and "the bytes are read";
//! * on the retention side, between "the delete transaction committed" and "the blob files
//!   are collected";
//! * on the write side, between "the temporary file has a prefix" and "the target has been
//!   published" (L2 §2: the three windows a kill can land in).
//!
//! It lives here, in the kernel, rather than in the store: the write windows are inside
//! `pet-tools`, which does not depend on `pet-store` — and a second copy of this machinery
//! next door would be two answers to "is this seam armed". `pet-store` re-exports it.
//!
//! A seam is inert unless a test arms it: [`hit`] loads one atomic and returns, so the cost
//! on the production path is that load. Arming is in-process only — there is no environment
//! variable and no command-line switch, so a shipped binary cannot be talked into stopping at
//! a seam.
//!
//! The crash probe this supports is honest about what it produces: a thread stopped at a
//! seam and then killed yields evidence about an **abrupt process exit** (`TerminateProcess`
//! on Windows, `SIGKILL` on Unix). It is not power loss and it says nothing about what the
//! filesystem does with unflushed page cache.

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

/// How many seams this process has armed; keeps the unarmed path off the lock.
static ARMED_COUNT: AtomicUsize = AtomicUsize::new(0);
/// True while at least one seam is armed. Read first by [`hit`].
static ARMED_ANY: AtomicBool = AtomicBool::new(false);

/// A latch one thread waits on and another opens.
struct Door {
    flag: Mutex<bool>,
    signal: Condvar,
}

impl Door {
    fn new() -> Door {
        Door {
            flag: Mutex::new(false),
            signal: Condvar::new(),
        }
    }

    fn open(&self) {
        *recover(self.flag.lock()) = true;
        self.signal.notify_all();
    }
}

struct Gate {
    hit: Door,
    released: Door,
}

impl Gate {
    fn mark_hit(&self) {
        self.hit.open();
    }

    fn wait_for_hit(&self, timeout: Duration) -> bool {
        let door = &self.hit;
        let mut hit = recover(door.flag.lock());
        let deadline = Instant::now() + timeout;
        while !*hit {
            let Some(left) = deadline.checked_duration_since(Instant::now()) else {
                return false;
            };
            let waited = door
                .signal
                .wait_timeout(hit, left)
                .unwrap_or_else(|poison| poison.into_inner());
            hit = waited.0;
            if waited.1.timed_out() && !*hit {
                return false;
            }
        }
        true
    }

    fn release(&self) {
        self.released.open();
    }

    fn wait_for_release(&self) {
        let door = &self.released;
        let mut released = recover(door.flag.lock());
        while !*released {
            released = recover(door.signal.wait(released));
        }
    }
}

/// A mutex guard that survives a panicking peer: a test that panics while a thread is
/// stopped at a seam must not turn every later seam into a poison error. The seam's job is
/// to report ordering, never to fail closed.
fn recover<T>(result: std::sync::LockResult<T>) -> T {
    result.unwrap_or_else(|poison| poison.into_inner())
}

/// The armed seams of this process, by name.
type Registry = Mutex<Vec<(String, Arc<Gate>)>>;

fn registry() -> &'static Registry {
    static REGISTRY: std::sync::OnceLock<Registry> = std::sync::OnceLock::new();
    REGISTRY.get_or_init(|| Mutex::new(Vec::new()))
}

/// An armed seam. Dropping it disarms the name, so a test cannot leak a seam into the next
/// test in the same binary.
pub struct Seam {
    name: String,
    gate: Arc<Gate>,
}

impl Seam {
    /// Waits until a thread has stopped at this seam. `false` means nothing reached it in
    /// time — that is a test failure, never a licence to carry on as if the window had been
    /// reached.
    pub fn wait_hit(&self, timeout: Duration) -> bool {
        self.gate.wait_for_hit(timeout)
    }

    /// Lets the stopped thread continue.
    pub fn release(&self) {
        self.gate.release();
    }

    pub fn name(&self) -> &str {
        &self.name
    }
}

impl Drop for Seam {
    fn drop(&mut self) {
        let mut entries = recover(registry().lock());
        if let Some(index) = entries
            .iter()
            .position(|(name, gate)| name == &self.name && Arc::ptr_eq(gate, &self.gate))
        {
            entries.remove(index);
            ARMED_COUNT.fetch_sub(1, Ordering::SeqCst);
            ARMED_ANY.store(ARMED_COUNT.load(Ordering::SeqCst) > 0, Ordering::SeqCst);
        }
    }
}

/// Arms `name`: the next thread to reach it stops there until [`Seam::release`].
pub fn arm(name: &str) -> Seam {
    let gate = Arc::new(Gate {
        hit: Door::new(),
        released: Door::new(),
    });
    let mut entries = recover(registry().lock());
    // One seam per name: two tests arming the same name would stop each other's threads,
    // and the second arm would silently shadow the first.
    assert!(
        !entries.iter().any(|(armed, _)| armed == name),
        "failpoint {name:?} is already armed"
    );
    entries.push((name.to_string(), Arc::clone(&gate)));
    ARMED_COUNT.fetch_add(1, Ordering::SeqCst);
    ARMED_ANY.store(true, Ordering::SeqCst);
    drop(entries);
    Seam {
        name: name.to_string(),
        gate,
    }
}

/// The seam a production path calls. Inert unless a test armed this name.
pub fn hit(name: &str) {
    if !ARMED_ANY.load(Ordering::SeqCst) {
        return;
    }
    let gate = {
        let entries = recover(registry().lock());
        entries
            .iter()
            .find(|(armed, _)| armed == name)
            .map(|(_, gate)| Arc::clone(gate))
    };
    let Some(gate) = gate else {
        return;
    };
    gate.mark_hit();
    gate.wait_for_release();
}

/// The seam between `blob_is_referenced` returning a reference and the bytes being read:
/// the window the read lease has to cover.
pub const BLOB_READ_AFTER_REFERENCE_CHECK: &str = "store.blob_read.after_reference_check";
/// The retention seam between the committed delete and blob collection.
pub const RETENTION_AFTER_COMMIT_BEFORE_BLOB_GC: &str =
    "store.retention.after_commit_before_blob_gc";
/// The retention seam immediately before one digest's bytes are removed.
pub const RETENTION_BEFORE_BLOB_REMOVE: &str = "store.retention.before_blob_remove";

/// L2 window W2: the temporary file holds a prefix of the new bytes and the target is
/// untouched. A kill here must leave the target as it was and the leftover temporary file
/// cleanable by name.
pub const WRITE_TEMP_PREFIXED: &str = "tools.write.temp_prefixed";
/// L2 window W2/W3 boundary: every byte is staged and durable, the publish has not happened.
/// This is the last instant at which "nothing was published" is still true.
pub const WRITE_BEFORE_PUBLISH: &str = "tools.write.before_publish";
/// L2 window W3: the rename succeeded, so the target holds the new bytes, and the rewind's
/// `after` credential has not reached the store yet.
pub const WRITE_AFTER_PUBLISH: &str = "tools.write.after_publish";

/// The window between "this operation is on the record as started" and "the tool has run".
///
/// It is the one place a real kill can land **inside** tool execution: the execute barrier
/// has been crossed (`authorized → started` is durable, the ledger counts the operation as
/// dispatched), and no result exists yet. A kill here is the shape
/// `contracts/turn-lifecycle.md` §3.1 calls tool state D — started, outcome unknown — and
/// the recovery that follows has to resolve it from evidence rather than re-run it.
///
/// Before this seam existed, that shape was only ever *manufactured* in tests: the crash was
/// written by hand as two events, so nothing proved that a real `TerminateProcess` between
/// those two statements leaves the records the recovery reads.
pub const EXECUTE_AFTER_STARTED: &str = "loop.execute.after_started";

/// The window between "the tool has returned" and "its result is on the record".
///
/// [`EXECUTE_AFTER_STARTED`] sits on the near side of the side effect, so a kill there leaves a
/// world the harness can still describe honestly: nothing ran, and "outcome unknown" is a
/// conservative over-approximation. This seam sits on the far side, and the world is the
/// opposite one — bytes are already on disk and the receipt that would say so never landed.
///
/// The two are separate seams, not one seam with a flag, because they are not one test:
///
/// * only here is recovery's **most dangerous** mistake observable. A recovery that resolved
///   `started` by assuming "no result means nothing happened" passes the near-side case —
///   nothing did happen — and false-passes there while silently licensing a branch to continue
///   over a file that already changed. Here that same assumption is caught by the effect being
///   visible on disk;
/// * only here does "do not replay" cost something. Re-running a call that never ran wastes a
///   step; re-running one that already wrote appends the effect twice. A replay guard tested
///   only on the near side is tested against the case where a replay would be harmless.
///
/// What recovery can read at this seam is identical to the near side on purpose: `started` is
/// durable, no `tool_result` exists, and nothing in the store can distinguish "may have
/// happened" from "did happen". That is precisely the argument for `manual_required` — the
/// machine cannot tell, so it must not decide.
pub const EXECUTE_AFTER_EFFECT: &str = "loop.execute.after_effect";

/// The window between the loop's `append_events` committing and its `publish_through`
/// running, while the loop holds the branch publication gate. Another writer may arrive here;
/// the gate keeps it out of the append/publish pair, and the written-id return path answers for
/// the loop's own rows even when a retry finds them already published.
pub const EMIT_AFTER_APPEND: &str = "loop.emit.after_append";

/// The window before the turn confirms that its steering queue was drained. A real user offer
/// can arrive beside this check; queue membership and the async-input epoch must agree atomically.
pub const STEERING_BEFORE_DRAIN_CONFIRMATION: &str = "loop.steering.before_drain_confirmation";

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;

    #[test]
    fn an_unarmed_seam_is_inert() {
        let started = Instant::now();
        hit("test.seam.unarmed");
        assert!(started.elapsed() < Duration::from_millis(50));
    }

    #[test]
    fn a_seam_stops_a_thread_until_it_is_released() {
        let seam = arm("test.seam.release");
        let (tx, rx) = mpsc::channel();
        let worker = std::thread::spawn(move || {
            hit("test.seam.release");
            tx.send(()).expect("send");
        });
        assert!(seam.wait_hit(Duration::from_secs(5)), "the thread stopped");
        assert!(
            rx.recv_timeout(Duration::from_millis(100)).is_err(),
            "a stopped thread has not moved on"
        );
        seam.release();
        rx.recv_timeout(Duration::from_secs(5))
            .expect("the released thread continues");
        worker.join().expect("join");
    }

    #[test]
    fn dropping_the_seam_disarms_it() {
        let seam = arm("test.seam.drop");
        drop(seam);
        let started = Instant::now();
        hit("test.seam.drop");
        assert!(started.elapsed() < Duration::from_millis(50));
        // Only this name: the counter is process-wide and other tests in this binary arm
        // their own seams concurrently.
        assert!(
            !recover(registry().lock())
                .iter()
                .any(|(name, _)| name == "test.seam.drop"),
            "dropping the seam removed its registration"
        );
    }
}
