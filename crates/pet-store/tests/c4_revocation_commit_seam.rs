//! The commit seam in its own test process: the failpoint registry is process-global, so
//! this test must not share a binary with tests that can reach the same seam.

use std::time::Duration;

use pet_store::C4_SOURCE_REVOCATION_BEFORE_COMMIT;

#[path = "support/c4_revocation.rs"]
mod c4_revocation_support;
use c4_revocation_support::*;

struct ReleaseOnDrop<'a>(&'a pet_kernel::failpoint::Seam);

impl Drop for ReleaseOnDrop<'_> {
    fn drop(&mut self) {
        self.0.release();
    }
}

#[test]
fn an_uncommitted_refusal_is_invisible_until_the_same_transaction_commits() {
    let root = temp_root("commit-seam");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("signed");
    let row_id = event_row(&root, "event:a").expect("row");
    corrupt_same_length(&store, &digest);

    let seam = pet_kernel::failpoint::arm(C4_SOURCE_REVOCATION_BEFORE_COMMIT);
    let release = ReleaseOnDrop(&seam);
    let writer_store = store.clone();
    let writer_identity = identity.clone();
    let writer_row = row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original");
    let worker = std::thread::spawn(move || {
        writer_store
            .c4_application_eligible(&writer_identity, WORKSPACE, PERSONA, &[writer_row])
            .expect("authority answers")
    });
    let reached = seam.wait_hit(Duration::from_secs(10));
    let before_commit = revoked_rows(&root);
    drop(release);
    assert!(reached, "the writer reached the commit seam");
    assert!(
        before_commit.is_empty(),
        "an uncommitted refusal is not readable yet"
    );
    assert_eq!(
        worker.join().expect("worker"),
        vec![pet_store::ApplicationVerdict::Deny]
    );
    assert_eq!(
        revoked_rows(&root),
        vec![row_id],
        "the same transaction committed the refusal"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}
