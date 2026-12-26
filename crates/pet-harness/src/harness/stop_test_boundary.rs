use std::fs;
use std::path::PathBuf;

use pet_kernel::Identity;

pub(crate) fn reach(stage: &str, identity: &Identity) -> bool {
    let Some(root) = std::env::var_os("PET_TEST_STOP_BOUNDARY") else {
        return false;
    };
    let Some(turn_id) = identity.turn_id.as_deref() else {
        return false;
    };
    let dir = PathBuf::from(root)
        .join(stage)
        .join(identity.session_id.replace(':', "-"));
    let release = dir.join("release");
    if !dir.is_dir() || release.exists() {
        return false;
    }
    fs::write(dir.join("turn"), turn_id).expect("record the gated turn");
    fs::write(dir.join("ready"), []).expect("announce the Stop test boundary");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    while !release.exists() {
        assert!(
            std::time::Instant::now() < deadline,
            "unreleased Stop test boundary: {stage}"
        );
        std::thread::sleep(std::time::Duration::from_millis(5));
    }
    true
}

/// Panics when the test process asked for a panic at this stage of exactly this turn.
///
/// The review runs **after** the turn's terminal, outside every `catch_unwind` in the entry
/// point — the one window where a test has to make the turn's lifetime guard unwind. Keyed by
/// turn so concurrently running tests cannot trip each other, and compiled only in debug builds,
/// like [`reach`]; `PET_TEST_PANIC_STAGE` carries `"<stage>:<turnId>"`.
pub(crate) fn panic_at(stage: &str, identity: &Identity) {
    let Some(wanted) = std::env::var_os("PET_TEST_PANIC_STAGE") else {
        return;
    };
    let wanted = wanted.to_string_lossy();
    let turn_id = identity.turn_id.as_deref().unwrap_or_default();
    if wanted == format!("{stage}:{turn_id}") {
        panic!("PET_TEST_PANIC_STAGE={wanted}");
    }
}
