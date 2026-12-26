//! Content-addressed blob storage.
//!
//! Order is the point: write to a temporary file, fsync it, rename to its
//! content address, then fsync the directory entry. Only after all of that may
//! an event carry the reference — which is why `blobRef.durability` is the
//! constant `fsynced` in the event schema and never a caller's promise.
//!
//! Two turns can land the same bytes at the same moment (the same answer text, the
//! same verification result), so landing is idempotent by construction: the
//! temporary name carries a process-wide sequence number, and a destination that
//! already exists is verified rather than trusted or overwritten.

#[cfg(unix)]
use std::fs::File;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use pet_kernel::canonical::{is_digest, sha256_digest};
use pet_kernel::BlobRef;

use crate::error::{CorruptionKind, StoreError};

const TMP_DIR: &str = "tmp";
const OBJECT_DIR: &str = "sha256";
const PREVIEW_LIMIT: usize = 512;

/// Distinguishes concurrent writers inside one process. A millisecond clock alone
/// is not enough: two threads that compute the same digest in the same millisecond
/// would build the same temporary path, which is exactly the collision that failed a
/// turn with `cannot create blob temp`.
static TMP_SEQUENCE: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug)]
pub struct BlobStore {
    root: PathBuf,
}

/// A stream written to a temporary file and hashed, not yet at its content address.
///
/// Owned by the caller between [`BlobStore::stage_stream`] and [`BlobStore::publish_stream`] so
/// a `put_stream_owned` can take its digest claim while the bytes are still invisible to
/// collection. Dropping it without publishing removes the temporary file — an abandoned stream
/// leaves nothing behind.
#[derive(Debug)]
pub(crate) struct StagedStream {
    digest: String,
    total: u64,
    tmp: PathBuf,
}

impl StagedStream {
    /// The digest these bytes hash to; known once the stream has ended.
    pub(crate) fn digest(&self) -> &str {
        &self.digest
    }
}

impl Drop for StagedStream {
    fn drop(&mut self) {
        if self.tmp.exists() {
            let _ = fs::remove_file(&self.tmp);
        }
    }
}

impl BlobStore {
    pub fn open(root: &Path) -> Result<BlobStore, StoreError> {
        let root = root.to_path_buf();
        fs::create_dir_all(root.join(TMP_DIR))
            .map_err(|error| StoreError::Io(format!("cannot create blob directory: {error}")))?;
        fs::create_dir_all(root.join(OBJECT_DIR))
            .map_err(|error| StoreError::Io(format!("cannot create blob directory: {error}")))?;
        Ok(BlobStore { root })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn path_for(&self, digest: &str) -> Result<PathBuf, StoreError> {
        let hex = digest
            .strip_prefix("sha256:")
            .ok_or_else(|| StoreError::IllegalState(format!("not a sha256 digest: {digest:?}")))?;
        if !is_digest(digest) {
            return Err(StoreError::IllegalState(format!(
                "not a sha256 digest: {digest:?}"
            )));
        }
        Ok(self.root.join(OBJECT_DIR).join(&hex[0..2]).join(hex))
    }

    /// Lands bytes and returns the reference an event may carry.
    ///
    /// Idempotent, including under concurrency: the second writer of the same content
    /// is a duplicate landing, not a conflict.
    pub fn put(&self, bytes: &[u8]) -> Result<BlobRef, StoreError> {
        let digest = sha256_digest(bytes);
        let final_path = self.path_for(&digest)?;
        if !final_path.is_file() {
            if let Some(parent) = final_path.parent() {
                fs::create_dir_all(parent).map_err(|error| {
                    StoreError::Io(format!("cannot create blob shard: {error}"))
                })?;
            }
            let tmp_path = self.temp_path(&digest);
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp_path)
                .map_err(|error| StoreError::Io(format!("cannot create blob temp: {error}")))?;
            file.write_all(bytes)
                .and_then(|_| file.sync_all())
                .map_err(|error| {
                    let _ = fs::remove_file(&tmp_path);
                    StoreError::Io(format!("cannot fsync blob: {error}"))
                })?;
            drop(file);
            match fs::rename(&tmp_path, &final_path) {
                Ok(()) => sync_dir(&final_path),
                Err(error) => {
                    let _ = fs::remove_file(&tmp_path);
                    if !final_path.is_file() {
                        return Err(StoreError::Io(format!("cannot publish blob: {error}")));
                    }
                    // Another writer won the address while this one was writing its
                    // own copy. Windows `rename` refuses to replace an existing file,
                    // so reaching here is normal under concurrency, not a failure —
                    // but the bytes that won have to be the bytes we meant to store.
                    self.verify_object(&final_path, &digest)?;
                }
            }
        } else {
            // The address is already occupied: verify instead of trusting the name or
            // overwriting it. A file that does not hash to its address is corruption
            // to be reported, never silently accepted as this content.
            self.verify_object(&final_path, &digest)?;
        }
        let preview = if bytes.len() <= PREVIEW_LIMIT {
            std::str::from_utf8(bytes)
                .ok()
                .map(|text| text.chars().take(200).collect::<String>())
        } else {
            None
        };
        Ok(BlobRef::from_digest(&digest, bytes.len() as u64, preview))
    }

    /// Reads a stream into a temporary file and hashes it, without publishing it yet.
    ///
    /// The bytes never reach their content address here, so a collection cannot see them: this
    /// is the step a `put_stream_owned` caller takes the ownership lease over `digest` after, and
    /// only the rename in [`BlobStore::publish_stream`] makes them visible — with the lease
    /// already held. A failure at any point removes the temporary file rather than leaking it.
    pub(crate) fn stage_stream(
        &self,
        reader: &mut dyn std::io::Read,
    ) -> Result<StagedStream, StoreError> {
        use sha2::{Digest, Sha256};
        let tmp = self.temp_path(&sha256_digest(b"stream"));
        let staged = (|| {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp)
                .map_err(|error| StoreError::Io(format!("cannot create blob stream: {error}")))?;
            let mut digest = Sha256::new();
            let mut total = 0u64;
            let mut buffer = [0u8; 8192];
            loop {
                let count = match reader.read(&mut buffer) {
                    Ok(0) => break,
                    Ok(count) => count,
                    Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(error) => {
                        return Err(StoreError::Io(format!("cannot read blob stream: {error}")));
                    }
                };
                file.write_all(&buffer[..count]).map_err(|error| {
                    StoreError::Io(format!("cannot write blob stream: {error}"))
                })?;
                digest.update(&buffer[..count]);
                total += count as u64;
            }
            file.sync_all()
                .map_err(|error| StoreError::Io(format!("cannot fsync blob stream: {error}")))?;
            Ok((format!("sha256:{:x}", digest.finalize()), total))
        })();
        match staged {
            Ok((digest, total)) => Ok(StagedStream { digest, total, tmp }),
            Err(error) => {
                let _ = fs::remove_file(&tmp);
                Err(error)
            }
        }
    }

    /// Publishes a staged stream under its content address and returns the reference.
    ///
    /// The rename is the act that makes the bytes reachable, so an owner that must hold the
    /// digest across "on disk" and "named by a record" takes its lease *before* calling this;
    /// here the bytes simply appear at the address a probe would then find protected. The
    /// temporary file is gone after a successful rename and is removed by `staged`'s `Drop` on
    /// any failure.
    pub(crate) fn publish_stream(&self, staged: &StagedStream) -> Result<BlobRef, StoreError> {
        let digest = &staged.digest;
        let destination = self.path_for(digest)?;
        fs::create_dir_all(destination.parent().expect("shard parent"))
            .map_err(|error| StoreError::Io(format!("cannot create blob shard: {error}")))?;
        match fs::rename(&staged.tmp, &destination) {
            Ok(()) => sync_dir(&destination),
            Err(_) if destination.is_file() => self.verify_object(&destination, digest)?,
            Err(error) => {
                return Err(StoreError::Io(format!(
                    "cannot publish blob stream: {error}"
                )));
            }
        }
        Ok(BlobRef::from_digest(digest, staged.total, None))
    }

    /// A temporary path unique to this write: process id, wall clock, a process-wide
    /// sequence number, and the digest prefix (which keeps a stray file identifiable).
    fn temp_path(&self, digest: &str) -> PathBuf {
        let sequence = TMP_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        self.root.join(TMP_DIR).join(format!(
            "{}-{}-{}-{}.tmp",
            std::process::id(),
            pet_kernel::time::now_epoch_millis(),
            sequence,
            &digest[7..19]
        ))
    }

    /// Proves the object at `path` still hashes to `digest`.
    fn verify_object(&self, path: &Path, digest: &str) -> Result<(), StoreError> {
        let bytes = fs::read(path).map_err(|error| {
            StoreError::Io(format!("cannot read blob {}: {error}", path.display()))
        })?;
        if sha256_digest(&bytes) != digest {
            return Err(StoreError::Corrupt {
                kind: CorruptionKind::Blob,
                detail: format!("blob contents do not match {digest}"),
                report: path.to_path_buf(),
            });
        }
        Ok(())
    }

    /// Reads bytes and proves they still hash to their address. A mismatch is
    /// blob corruption, reported — never papered over with a partial read.
    pub fn get(&self, digest: &str) -> Result<Vec<u8>, StoreError> {
        let path = self.path_for(digest)?;
        let bytes = match fs::read(&path) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                return Err(StoreError::Corrupt {
                    kind: CorruptionKind::Blob,
                    detail: format!(
                        "blob {digest} is referenced but missing at {}",
                        path.display()
                    ),
                    report: path,
                });
            }
            Err(error) => {
                return Err(StoreError::Io(format!(
                    "cannot read blob {}: {error}",
                    path.display()
                )));
            }
        };
        if sha256_digest(&bytes) != digest {
            return Err(StoreError::Corrupt {
                kind: CorruptionKind::Blob,
                detail: format!("blob contents do not match {digest}"),
                report: path,
            });
        }
        Ok(bytes)
    }

    pub fn exists(&self, digest: &str) -> bool {
        self.path_for(digest)
            .map(|path| path.is_file())
            .unwrap_or(false)
    }

    /// Removes the bytes behind a content address.
    ///
    /// Returns `false` when they were already absent — collection is idempotent, and
    /// "there was nothing to delete" is not an error. Only a caller that has proved
    /// nothing references the digest may call this (`Store::prune` asks
    /// `blob_is_referenced` first); the store is content-addressed, so a digest two
    /// records share is not this function's problem to detect.
    pub fn remove(&self, digest: &str) -> Result<bool, StoreError> {
        let path = self.path_for(digest)?;
        match fs::remove_file(&path) {
            Ok(()) => {
                sync_dir(&path);
                Ok(true)
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
            Err(error) => Err(StoreError::Io(format!(
                "cannot remove blob {}: {error}",
                path.display()
            ))),
        }
    }
}

#[cfg(unix)]
fn sync_dir(path: &Path) {
    if let Some(parent) = path.parent() {
        if let Ok(dir) = File::open(parent) {
            let _ = dir.sync_all();
        }
    }
}

/// NTFS journals the directory entry itself and `std` cannot open a directory
/// for `fsync` on Windows. The file bytes are synced before the rename; the
/// directory-entry durability is the filesystem's, and that is stated in the
/// evidence report rather than claimed here.
#[cfg(not(unix))]
fn sync_dir(_path: &Path) {}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_root(label: &str) -> PathBuf {
        let root = std::env::temp_dir().join(format!(
            "pet-store-blob-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).expect("root");
        root
    }

    #[test]
    fn landing_is_content_addressed_and_idempotent() {
        let root = temp_root("put");
        let blobs = BlobStore::open(&root.join("blobs")).expect("blob store");
        let first = blobs.put(b"hello").expect("put");
        let second = blobs.put(b"hello").expect("put again");
        assert_eq!(first, second);
        assert_eq!(first.blob_id, format!("blob:{}", first.digest));
        assert_eq!(first.durability, "fsynced");
        assert!(first.reachable);
        assert_eq!(blobs.get(&first.digest).expect("get"), b"hello".to_vec());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn a_tampered_blob_is_reported_not_returned() {
        let root = temp_root("tamper");
        let blobs = BlobStore::open(&root.join("blobs")).expect("blob store");
        let reference = blobs.put(b"authentic").expect("put");
        let path = blobs.path_for(&reference.digest).expect("path");
        fs::write(&path, b"tampered!").expect("tamper");
        let error = blobs.get(&reference.digest).expect_err("must fail");
        assert_eq!(error.code(), "blob_missing");
        assert!(matches!(
            error,
            StoreError::Corrupt {
                kind: CorruptionKind::Blob,
                ..
            }
        ));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn a_missing_blob_is_an_error_not_empty_content() {
        let root = temp_root("missing");
        let blobs = BlobStore::open(&root.join("blobs")).expect("blob store");
        let digest = sha256_digest(b"never landed");
        let error = blobs.get(&digest).expect_err("must fail");
        assert_eq!(error.code(), "blob_missing");
        let _ = fs::remove_dir_all(&root);
    }
    /// Two turns that finish at the same moment produce the same answer text, and two
    /// verifications of the same command produce the same evidence blob. Landing the
    /// same bytes twice at once must therefore be ordinary, not an error: the address
    /// is the identity, so the second writer is a duplicate, not a conflict.
    ///
    /// Before this test the temporary file name was `pid-millis-digestprefix`, which two
    /// threads in the same millisecond compute identically; the loser's `create_new`
    /// failed with `ERROR_FILE_EXISTS` and the whole turn failed with
    /// `store: io: cannot create blob temp`.
    #[test]
    fn concurrent_puts_of_the_same_content_all_succeed() {
        let root = temp_root("put-race");
        let blobs = BlobStore::open(&root.join("blobs")).expect("blob store");
        let bytes = b"the same answer from two turns at the same millisecond".to_vec();
        let mut handles = Vec::new();
        for _ in 0..8 {
            let blobs = blobs.clone();
            let bytes = bytes.clone();
            handles.push(std::thread::spawn(move || blobs.put(&bytes)));
        }
        for handle in handles {
            let reference = handle
                .join()
                .expect("the writer thread must not panic")
                .expect("a duplicate write must not fail");
            assert_eq!(reference.digest, sha256_digest(&bytes));
            assert_eq!(reference.total_bytes, bytes.len() as u64);
        }
        assert_eq!(blobs.get(&sha256_digest(&bytes)).expect("read back"), bytes);
        // No temporary file may survive a successful publish.
        let leftovers: Vec<_> = std::fs::read_dir(blobs.root().join("tmp"))
            .expect("tmp dir")
            .filter_map(|entry| entry.ok())
            .map(|entry| entry.file_name().to_string_lossy().to_string())
            .collect();
        assert!(
            leftovers.is_empty(),
            "temporary files left behind: {leftovers:?}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The publish step must tolerate a destination that appeared while this writer was
    /// still writing its own copy: the file at a content address is the content, so the
    /// race is a duplicate landing, and a mismatching existing file is corruption that
    /// must be reported rather than overwritten.
    #[test]
    fn publishing_onto_an_existing_object_verifies_instead_of_overwriting() {
        let root = temp_root("publish-race");
        let blobs = BlobStore::open(&root.join("blobs")).expect("blob store");
        let bytes = b"landed by somebody else first";
        let reference = blobs.put(bytes).expect("first put");
        let path = blobs.path_for(&reference.digest).expect("path");
        // A second put of the same content takes the fast path.
        blobs.put(bytes).expect("duplicate put");
        assert_eq!(std::fs::read(&path).expect("bytes"), bytes.to_vec());

        // A corrupt file already sitting at the address is not silently replaced.
        fs::write(&path, b"someone wrote the wrong bytes here").expect("corrupt");
        let error = blobs.put(bytes).expect_err("corruption must be reported");
        assert_eq!(error.code(), "blob_missing");
        assert_eq!(
            std::fs::read(&path).expect("bytes"),
            b"someone wrote the wrong bytes here".to_vec(),
            "the corrupt object must be left for repair, not overwritten"
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}
