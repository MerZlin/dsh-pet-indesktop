//! L2 §2: a kill between "the temporary file has a prefix" and "the target is published".
//!
//! The rule under test is one sentence: **a kill leaves either the whole old file or the
//! whole new one, never half of either, and never a target the reader cannot classify.**
//! Three windows are reachable, and each one is a different answer:
//!
//! | window | target on disk | what a reader may claim |
//! |---|---|---|
//! | W2 `WRITE_TEMP_PREFIXED` | the old bytes (or nothing) | nothing was published |
//! | W2/W3 `WRITE_BEFORE_PUBLISH` | the old bytes (or nothing) | nothing was published |
//! | W3 `WRITE_AFTER_PUBLISH` | the **new** bytes | it may have been published — never "nothing happened" |
//!
//! The probe kills a real process at the seam rather than calling `cancel` or sleeping:
//! a cancelled thread unwinds and flushes, which is the opposite of what a user's power
//! button, a crash, or a Task Manager "End task" does.
//!
//! **What this file does not prove.** The ledger half — `no_effect` for a write that never
//! crossed the execute barrier, `uncertain` for one that did and left no credential, and the
//! case where the file *looks* old and must still read uncertain — is already pinned in
//! `l2_rewind_availability.rs`, which is a pure store question and is a better home for it
//! than a killed process would be. What is left over is the panel's own wording, which is a
//! product test and is listed in the ledger's remaining work: §2 requires every window to
//! cover the bytes, the RPC *and* the panel text, and this file covers the first.

use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use pet_kernel::failpoint;

const CHILD_FLAG: &str = "L2_KILL_CHILD";
const CHILD_ROOT: &str = "L2_KILL_ROOT";
const CHILD_MARKER: &str = "L2_KILL_MARKER";
const CHILD_SEAM: &str = "L2_KILL_SEAM";
const CHILD_CONTENT: &str = "L2_KILL_CONTENT";
const CHILD_EXISTING: &str = "L2_KILL_EXISTING";
const TEST_NAME: &str = "kill_windows_driver";

/// The bytes already in the file, when the fixture starts with one.
const BEFORE: &[u8] = b"the bytes that were there before the write";
/// The bytes the tool is trying to write.
const AFTER: &[u8] = b"the bytes the write was publishing when the process died mid-flight";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-l2-kill-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("scratch dir");
    root
}

/// The child: arms one seam, starts the publish, and stops where the seam says.
///
/// It never unwinds past the seam — the parent kills it there, which is the whole point.
fn run_child() -> ! {
    let root = PathBuf::from(std::env::var(CHILD_ROOT).expect("child root"));
    let marker = PathBuf::from(std::env::var(CHILD_MARKER).expect("child marker"));
    let seam_name = std::env::var(CHILD_SEAM).expect("child seam");
    let content = std::env::var(CHILD_CONTENT).expect("child content");
    let seam = failpoint::arm(&seam_name);
    let target = root.join("target.txt");
    std::thread::spawn(move || {
        let _ = pet_tools::write_atomically(&target, content.as_bytes());
    });
    if !seam.wait_hit(Duration::from_secs(60)) {
        // Nothing reached the seam: the parent has to see a failure, not a timeout.
        std::fs::write(&marker, b"missed").expect("write marker");
        std::process::exit(4);
    }
    std::fs::write(&marker, seam_name.as_bytes()).expect("write marker");
    // The parent kills this process; the loop is only here so nothing else runs.
    loop {
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn kill_windows_driver() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    // The parent's own body is the four cases below, so this driver does nothing itself.
}

fn kill_at(seam: &str, label: &str, existing: bool) {
    let root = temp_root(label);
    let target = root.join("target.txt");
    if existing {
        std::fs::write(&target, BEFORE).expect("seed the old bytes");
    }

    let marker = root.join("crash-marker");
    let mut child = Command::new(std::env::current_exe().expect("test executable"))
        .arg("--exact")
        .arg(TEST_NAME)
        .arg("--test-threads=1")
        .env(CHILD_FLAG, "1")
        .env(CHILD_ROOT, &root)
        .env(CHILD_MARKER, &marker)
        .env(CHILD_SEAM, seam)
        .env(CHILD_CONTENT, String::from_utf8_lossy(AFTER).to_string())
        .env(CHILD_EXISTING, if existing { "1" } else { "0" })
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn the crash child");

    let deadline = Instant::now() + Duration::from_secs(120);
    while Instant::now() < deadline {
        if marker.is_file() {
            break;
        }
        if let Some(status) = child.try_wait().expect("poll the child") {
            let note = std::fs::read_to_string(&marker).unwrap_or_default();
            panic!("the child left before reaching the seam ({status:?}), marker: {note:?}");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let reached = std::fs::read_to_string(&marker).unwrap_or_default();
    assert_eq!(
        reached, seam,
        "the child stopped at the expected seam; it reported {reached:?}"
    );
    // Abrupt termination: the process never unwinds, never flushes, never returns.
    child.kill().expect("kill the stopped child");
    let status = child.wait().expect("reap the child");
    assert!(
        !status.success(),
        "the probe has to end in a kill, not a clean exit: {status:?}"
    );

    // -- what the restart must find -----------------------------------
    //
    // The one rule that holds in every window: the target is the whole old file, nothing, or
    // the whole new one. A prefix of either is the failure this whole batch exists to
    // prevent, and it is checked first because every later assertion depends on it.
    let landed = std::fs::read(&target).ok();
    match landed.as_deref() {
        Some(bytes) if bytes == BEFORE => {}
        Some(bytes) if bytes == AFTER => {}
        None if !existing => {}
        other => panic!(
            "{label}: the target is neither the old file nor the new one — a kill produced a \
             partial write ({:?} bytes)",
            other.map(<[u8]>::len)
        ),
    }

    match seam {
        failpoint::WRITE_TEMP_PREFIXED | failpoint::WRITE_BEFORE_PUBLISH => {
            if existing {
                assert_eq!(
                    std::fs::read(&target).expect("the old file"),
                    BEFORE,
                    "{label}: nothing survives to the target before the publish"
                );
            } else {
                assert!(
                    !target.exists(),
                    "{label}: a create that never published leaves no file"
                );
            }
        }
        failpoint::WRITE_AFTER_PUBLISH => {
            assert_eq!(
                std::fs::read(&target).expect("the published file"),
                AFTER,
                "{label}: the rename happened, so the new bytes are what a reader finds"
            );
        }
        other => panic!("{label}: unexpected seam {other}"),
    }

    // The leftover, when there is one, is identifiable by name: that is what lets a restart
    // clear only files this tool wrote, without touching a neighbour that happens to look
    // similar.
    for entry in std::fs::read_dir(&root)
        .expect("read the scratch dir")
        .flatten()
    {
        let name = entry.file_name().to_string_lossy().to_string();
        if name == "target.txt" || name == "crash-marker" || name == "store" {
            continue;
        }
        assert!(
            is_our_temp_name(&name),
            "{label}: a leftover that this tool cannot recognise is a leftover nobody dares \
             delete: {name}"
        );
    }

    let _ = std::fs::remove_dir_all(&root);
}

/// Whether a name is one [`pet_tools::write_atomically`] could have written.
///
/// The shape is `.<target name>.tmp-<pid>`; a restart uses it to decide what it may reclaim.
fn is_our_temp_name(name: &str) -> bool {
    let stripped = name.strip_prefix('.').unwrap_or(name);
    match stripped.rsplit_once(".tmp-") {
        Some((target, pid)) => {
            !target.is_empty() && !pid.is_empty() && pid.chars().all(|c| c.is_ascii_digit())
        }
        None => false,
    }
}

/// W2 on an existing file: the target still holds the old bytes.
#[test]
fn a_kill_with_a_prefixed_temporary_file_keeps_the_old_bytes() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(failpoint::WRITE_TEMP_PREFIXED, "prefixed-existing", true);
}

/// W2 on a create: the path does not appear.
#[test]
fn a_kill_with_a_prefixed_temporary_file_leaves_no_new_file() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(failpoint::WRITE_TEMP_PREFIXED, "prefixed-create", false);
}

/// The last instant before the publish: staged, durable, and still nothing published.
#[test]
fn a_kill_just_before_the_publish_keeps_the_old_bytes() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(
        failpoint::WRITE_BEFORE_PUBLISH,
        "before-publish-existing",
        true,
    );
}

/// The same instant on a create.
#[test]
fn a_kill_just_before_the_publish_leaves_no_new_file() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(
        failpoint::WRITE_BEFORE_PUBLISH,
        "before-publish-create",
        false,
    );
}

/// W3: the rename happened and the credential did not, so the file **has** changed.
#[test]
fn a_kill_after_the_publish_leaves_the_new_bytes() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(
        failpoint::WRITE_AFTER_PUBLISH,
        "after-publish-existing",
        true,
    );
}

/// The same window on a create: the file exists, and that is the fact the reader must report.
#[test]
fn a_kill_after_the_publish_leaves_the_new_file_in_place() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(
        failpoint::WRITE_AFTER_PUBLISH,
        "after-publish-create",
        false,
    );
}
