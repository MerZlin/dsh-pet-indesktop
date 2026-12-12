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
