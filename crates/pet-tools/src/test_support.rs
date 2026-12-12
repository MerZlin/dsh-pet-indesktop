//! Shared scaffolding for the submodule unit tests.
//!
//! `cargo test` runs the tests of every module in one process, so each test gets
//! its own directory named after itself; nothing is shared between them.

use std::path::PathBuf;

use pet_kernel::Identity;
use pet_kernel::ToolContext;

pub(crate) fn context(root: &std::path::Path, operation: &str) -> ToolContext {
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

pub(crate) fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

pub(crate) fn normalized(path: &std::path::Path) -> String {
    pet_kernel::paths::display_path(path)
}

pub(crate) fn write_file(path: &std::path::Path, text: &str) {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).expect("parent");
    }
    std::fs::write(path, text).expect("write fixture");
}

/// A directory link at `link` pointing at `target`.
///
/// Junctions on Windows, symlinks elsewhere: a junction needs no privilege, which is what
/// makes a test that exercises the out-of-workspace guard runnable on an ordinary account.
/// `false` means the platform refused to create it, and the caller must say so rather than
/// quietly passing a test whose fixture never existed.
pub(crate) fn link_dir(target: &std::path::Path, link: &std::path::Path) -> bool {
    #[cfg(windows)]
    {
        std::process::Command::new("cmd")
            .args([
                "/c",
                "mklink",
                "/J",
                &link.display().to_string(),
                &target.display().to_string(),
            ])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .map(|status| status.success())
            .unwrap_or(false)
    }
    #[cfg(not(windows))]
    {
        std::os::unix::fs::symlink(target, link).is_ok()
    }
}
