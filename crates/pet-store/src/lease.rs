//! The single-writer lease.
//!
//! A file lock is the only judge of "I am the sole writer": a pid probe is
//! diagnostics, because pids are reused and a process can be alive without
//! holding the store. The lock — not the pid — decides. The lease file also
//! carries the holder's identity so a second process can fail with evidence
//! instead of a bare "busy".

use std::fs::{File, OpenOptions, TryLockError};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::error::StoreError;

/// The file that carries the OS lock. On Windows the byte-range lock is
/// mandatory — once this process holds it, no other handle can read the locked
/// bytes — so the holder's identity lives in a separate, unlocked sidecar
/// ([`LEASE_CONTENT_FILE`]) that a refused second writer can still read.
pub const LEASE_FILE: &str = "store.lease";
pub const LEASE_CONTENT_FILE: &str = "store.lease.json";

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LeaseHolder {
    pub profile_id: String,
    pub instance_id: String,
    pub instance_epoch: u64,
    pub pid: u32,
    pub started_at: String,
    pub executable: String,
}

/// Holds the OS lock for as long as the value lives. Dropping it releases the
/// lock (and the OS releases it on process death, which is the property a
/// crashed harness relies on).
pub struct LeaseGuard {
    file: File,
    path: PathBuf,
    holder: LeaseHolder,
}

impl LeaseGuard {
    pub fn acquire(dir: &Path, holder: LeaseHolder) -> Result<LeaseGuard, StoreError> {
        std::fs::create_dir_all(dir)
            .map_err(|error| StoreError::Io(format!("cannot create store directory: {error}")))?;
        let path = dir.join(LEASE_FILE);
        let content_path = dir.join(LEASE_CONTENT_FILE);
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&path)
            .map_err(|error| StoreError::Io(format!("cannot open lease file: {error}")))?;
        match file.try_lock() {
            Ok(()) => {}
            Err(TryLockError::WouldBlock) => {
                return Err(StoreError::LeaseHeld {
                    path: path.clone(),
                    holder: read_holder(&content_path).map(Box::new),
                });
            }
            Err(TryLockError::Error(error)) => {
                return Err(StoreError::Io(format!("cannot lock lease file: {error}")));
            }
        }
        let text = serde_json::to_vec_pretty(&holder)
            .map_err(|error| StoreError::Io(format!("cannot encode lease holder: {error}")))?;
        let mut writer = &file;
        writer
            .seek(SeekFrom::Start(0))
            .and_then(|_| writer.set_len(0))
            .and_then(|_| writer.write_all(&text))
            .and_then(|_| writer.sync_all())
            .map_err(|error| StoreError::Io(format!("cannot write lease file: {error}")))?;
        std::fs::write(&content_path, &text).map_err(|error| {
            StoreError::Io(format!("cannot write lease holder sidecar: {error}"))
        })?;
        Ok(LeaseGuard {
            file,
            path: content_path,
            holder,
        })
    }

    pub fn holder(&self) -> &LeaseHolder {
        &self.holder
    }

    pub fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for LeaseGuard {
    fn drop(&mut self) {
        let _ = self.file.unlock();
        let _ = std::fs::remove_file(&self.path);
    }
}

pub fn read_holder(path: &Path) -> Option<LeaseHolder> {
    let mut text = String::new();
    File::open(path).ok()?.read_to_string(&mut text).ok()?;
    serde_json::from_str(&text).ok()
}
