//! Test support: throwaway copies of the harness worktree.
//!
//! The gates must hold on a tree that only contains sources — no `target/`, no
//! `.git`, no previously generated artifacts. Every test builds such a copy and
//! drives the real `xtask` binary against it.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

static COUNTER: AtomicUsize = AtomicUsize::new(0);

pub struct TempTree {
    pub root: PathBuf,
    pub petcore: PathBuf,
}

impl TempTree {
    pub fn new(label: &str) -> TempTree {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let root = std::env::temp_dir().join(format!(
            "pet-types-gate-{label}-{}-{nanos}-{unique}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).expect("create temp root");
        let petcore = root.join("petcore-5.0");
        fs::create_dir_all(petcore.join("petcore").join("harness_client")).expect("create petcore");
        TempTree { root, petcore }
    }

    pub fn workspace_root() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("xtask sits inside the workspace")
            .to_path_buf()
    }

    /// Copies the tracked sources of the harness worktree into the temp root.
    pub fn copy_sources(&self) {
        let source = TempTree::workspace_root();
        for name in [
            "Cargo.toml",
            "Cargo.lock",
            "rust-toolchain.toml",
            "contracts",
        ] {
            let from = source.join(name);
            if from.is_file() {
                fs::copy(&from, self.root.join(name)).expect("copy file");
            } else if from.is_dir() {
                copy_dir(&from, &self.root.join(name));
            }
        }
        for dir in ["crates", "xtask"] {
            let from = source.join(dir);
            for entry in fs::read_dir(&from).expect("read source dir") {
                let entry = entry.expect("dir entry");
                let path = entry.path();
                let target = self.root.join(dir).join(entry.file_name());
                if path.is_dir() {
                    if entry.file_name() == "target" {
                        continue;
                    }
                    copy_dir(&path, &target);
                } else {
                    fs::create_dir_all(target.parent().expect("parent")).expect("mkdir");
                    fs::copy(&path, &target).expect("copy file");
                }
            }
        }
    }

    pub fn xtask(&self, args: &[&str]) -> Output {
        let mut command = Command::new(env!("CARGO_BIN_EXE_xtask"));
        command.arg(args[0]);
        command.arg("--root").arg(&self.root);
        for arg in &args[1..] {
            command.arg(arg);
        }
        command.output().expect("run xtask")
    }

    pub fn xtask_with_petcore(&self, args: &[&str]) -> Output {
        let mut command = Command::new(env!("CARGO_BIN_EXE_xtask"));
        command.arg(args[0]);
        command.arg("--root").arg(&self.root);
        command.arg("--petcore").arg(&self.petcore);
        for arg in &args[1..] {
            command.arg(arg);
        }
        command.output().expect("run xtask")
    }

    pub fn path(&self, relative: &str) -> PathBuf {
        self.root.join(relative)
    }

    pub fn read(&self, relative: &str) -> String {
        fs::read_to_string(self.path(relative))
            .unwrap_or_else(|error| panic!("{relative}: {error}"))
    }

    pub fn write(&self, relative: &str, contents: &str) {
        let path = self.path(relative);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).expect("mkdir");
        }
        fs::write(path, contents).expect("write");
    }

    pub fn generated_contracts(&self) -> Vec<String> {
        let dir = self.path("contracts");
        let mut out: Vec<String> = fs::read_dir(&dir)
            .expect("contracts dir")
            .filter_map(|entry| entry.ok())
            .map(|entry| entry.file_name().to_string_lossy().to_string())
            .filter(|name| name.ends_with(".schema.json") || name == "schema-manifest.json")
            .collect();
        out.sort();
        out
    }
}

impl Drop for TempTree {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn copy_dir(from: &Path, to: &Path) {
    fs::create_dir_all(to).expect("create dir");
    for entry in fs::read_dir(from).expect("read dir") {
        let entry = entry.expect("dir entry");
        let name = entry.file_name();
        if name == "target" || name == ".git" || name == "__pycache__" {
            continue;
        }
        let source = entry.path();
        let target = to.join(&name);
        if source.is_dir() {
            copy_dir(&source, &target);
        } else {
            fs::copy(&source, &target).expect("copy file");
        }
    }
}

pub fn stdout(output: &Output) -> String {
    format!(
        "status={:?}\nstdout:\n{}\nstderr:\n{}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    )
}
