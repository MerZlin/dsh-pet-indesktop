//! The executable's self-report surface: `version` and the version fields `doctor`
//! publishes.
//!
//! The packaging stage compares a manifest it writes next to the shipped binary with
//! what the binary itself prints, so "the packaged binary is the build we recorded"
//! is a machine check rather than a convention. That only works if the self-report
//! reflects `CARGO_PKG_VERSION` — which is what these tests pin.

use std::path::PathBuf;
use std::process::Command;

use serde_json::Value;

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn expected_target() -> String {
    format!("{}-{}", std::env::consts::ARCH, std::env::consts::OS)
}

#[test]
fn version_reports_the_package_version_and_the_compiled_target() {
    let output = Command::new(binary())
        .arg("version")
        .output()
        .expect("run `pet-harness version`");
    assert!(
        output.status.success(),
        "version must exit 0, got {:?}: {}",
        output.status.code(),
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value =
        serde_json::from_slice(&output.stdout).expect("version prints one JSON object");
    assert_eq!(report["name"], "pet-harness", "{report}");
    assert_eq!(
        report["version"],
        env!("CARGO_PKG_VERSION"),
        "the self-report must be the crate version the binary was built from: {report}"
    );
    assert_eq!(report["target"], expected_target(), "{report}");
}

#[test]
fn doctor_publishes_the_same_version_and_target() {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-cli-surface-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    let output = Command::new(binary())
        .arg("doctor")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .output()
        .expect("run `pet-harness doctor`");
    let report: Value =
        serde_json::from_slice(&output.stdout).expect("doctor prints one JSON object");
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(
        report["harnessVersion"],
        env!("CARGO_PKG_VERSION"),
        "{report}"
    );
    assert_eq!(report["target"], expected_target(), "{report}");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn version_is_reachable_through_the_usual_version_flags() {
    for flag in ["--version", "-V"] {
        let output = Command::new(binary())
            .arg(flag)
            .output()
            .expect("run the version flag");
        assert!(output.status.success(), "{flag} must exit 0");
        let report: Value = serde_json::from_slice(&output.stdout).expect("JSON self-report");
        assert_eq!(
            report["version"],
            env!("CARGO_PKG_VERSION"),
            "{flag}: {report}"
        );
    }
}
