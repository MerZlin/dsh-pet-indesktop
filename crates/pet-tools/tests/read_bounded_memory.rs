//! A bounded read costs the answer, not the file — measured in a process of its own.
//!
//! This assertion has to run alone. It reads the **process's own peak working set**, which
//! is global to the process and monotonic: nothing lowers it, and any other allocation
//! raises it. Inside `src/lib.rs` it shared a binary with ~190 other tests running on
//! parallel threads, so their allocations landed inside this test's measurement window —
//! one run measured 12 701 696 bytes of growth for a 32 MiB file against a 12 MiB ceiling
//! and failed, and the next run of the same code passed. A threshold that reads the whole
//! process cannot be attributed to one test while that test shares a process.
//!
//! An integration-test file gets its own process, so the ceiling keeps its number and now
//! measures what it says it measures: 32 MiB of file read to answer with one page must not
//! grow this process by 12 MiB.
#![cfg(windows)]

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};

use pet_tools::FsRead;

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        )
        .with_turn("turn:t1")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        // A fixture that never states it is a fenced fixture: the fence is the
        // default, and the open context is built explicitly where a test wants one.
        outside_workspace: false,
    }
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn normalized(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// The peak working set of this process: a tool that reads a file whole to answer with one
/// page of it costs the file's size in memory, and that cost is what "bounded read" has to
/// remove.
fn peak_working_set_bytes() -> u64 {
    use windows_sys::Win32::System::ProcessStatus::{
        GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS,
    };
    use windows_sys::Win32::System::Threading::GetCurrentProcess;
    let mut counters = PROCESS_MEMORY_COUNTERS {
        cb: std::mem::size_of::<PROCESS_MEMORY_COUNTERS>() as u32,
        ..Default::default()
    };
    // SAFETY: the counter struct is sized by `cb` and owned by this frame.
    unsafe {
        GetProcessMemoryInfo(GetCurrentProcess(), &mut counters, counters.cb);
    }
    counters.PeakWorkingSetSize as u64
}

/// A file whose bytes are all zeros, created at its final length: NTFS extends the file
/// without writing them, so the fixture costs disk nothing and reads as zeros.
fn sparse_file(path: &Path, bytes: u64) {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).expect("parent");
    }
    let file = std::fs::File::create(path).expect("create sparse file");
    file.set_len(bytes).expect("extend the file");
}

/// Reading a large file to answer with its first page used to cost the whole file in memory —
/// twice, once for the observed version and once for the answer. The peak working set of this
/// process is the measurement: a bounded read adds nothing to it.
///
/// The file is 32 MiB rather than gigabytes because the fixture is hashed twice in a debug
/// build; 32 MiB is already an order of magnitude above the 12 MiB the test allows the
/// process to grow by.
#[tokio::test]
async fn a_read_of_a_large_file_costs_the_answer_and_not_the_file() {
    let dir = temp_dir("read-bounded");
    let big = dir.join("big.log");
    let size = 32 * 1024 * 1024;
    sparse_file(&big, size);
    let ctx = context(&dir, "operation:o1");
    let before = peak_working_set_bytes();
    let prepared = FsRead::default()
        .prepare(&json!({"path": normalized(&big)}), &ctx)
        .expect("prepare");
    let execution = FsRead::default()
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    let grew = peak_working_set_bytes().saturating_sub(before);
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(
        execution.truncated,
        "32 MiB does not fit one page: {}",
        execution.summary
    );
    // A file of zeros is one line of one-byte characters, so the character ceiling is the one
    // that arrives first and the answer is exactly it: the page, never the file. The number comes
    // out of the answer (`maxChars`), which is the same number the tool says it cut by.
    let details = execution.details.clone().expect("details");
    let max_chars = details["maxChars"]
        .as_u64()
        .expect("the answer states its character ceiling");
    assert_eq!(details["limitHit"], json!("max_chars"), "{details}");
    assert_eq!(
        execution
            .output
            .as_deref()
            .map(|bytes| String::from_utf8_lossy(bytes).chars().count() as u64),
        Some(max_chars),
        "the answer is the declared ceiling, not the file"
    );
    assert!(
        grew < 12 * 1024 * 1024,
        "a bounded read must not grow the process by the file's size: the peak working \
         set grew by {grew} byte(s) for a {size} byte file"
    );
    let _ = std::fs::remove_dir_all(&dir);
}
