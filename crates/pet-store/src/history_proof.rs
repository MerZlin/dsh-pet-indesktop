use std::io::Read;

use pet_kernel::canonical::{is_digest, sha256_digest};
use pet_kernel::Identity;
use rusqlite::{Connection, OptionalExtension};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::{classify_sqlite, BlobStore, StoreError};

const KEY: &str = "c4_source_proof_v1";
pub(super) const MAX_ORIGINAL_BYTES: u64 = 64 * 1024;
const EXCERPT_CHARS: usize = 96;
const BLOCK: usize = 64;

/// HMAC-SHA256 over the crate's existing digest: the store needs one tag, not a crypto stack.
fn hmac(key: &[u8; 32], message: &[u8]) -> [u8; 32] {
    let mut padded = [0u8; BLOCK];
    padded[..key.len()].copy_from_slice(key);
    let mut inner = Sha256::new();
    inner.update(padded.map(|byte| byte ^ 0x36));
    inner.update(message);
    let inner = inner.finalize();
    let mut outer = Sha256::new();
    outer.update(padded.map(|byte| byte ^ 0x5c));
    outer.update(inner);
    outer.finalize().into()
}

pub(super) fn load_key(conn: &Connection) -> Result<[u8; 32], StoreError> {
    let secret: Option<Vec<u8>> = conn
        .query_row("SELECT value FROM meta WHERE key=?1", [KEY], |row| {
            row.get(0)
        })
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let invalid = || StoreError::IllegalState("invalid C4 source signing key".into());
    match secret {
        Some(secret) => secret.try_into().map_err(|_| invalid()),
        None => {
            // SQLite's own CSPRNG: the store already owns this connection, so the seed needs
            // no new dependency and never leaves the profile directory.
            let secret: Vec<u8> = conn
                .query_row("SELECT randomblob(32)", [], |row| row.get(0))
                .map_err(|error| classify_sqlite(&error))?;
            conn.execute(
                "INSERT INTO meta (key,value) VALUES (?1,?2)",
                (KEY, secret.as_slice()),
            )
            .map_err(|error| classify_sqlite(&error))?;
            secret.try_into().map_err(|_| invalid())
        }
    }
}

pub(super) struct Scope<'a> {
    pub identity: &'a Identity,
    pub workspace: &'a str,
    pub persona: &'a str,
    pub history_floor: i64,
    pub history_revision: u64,
    pub declaration: Option<u64>,
    pub fact_revision: i64,
    pub forget_floor: i64,
}

impl Scope<'_> {
    pub(super) fn contains(&self, row: i64) -> bool {
        row > self.history_floor.max(self.forget_floor)
    }

    fn message(&self, row: &Source<'_>, excerpt: &str) -> Vec<u8> {
        serde_json::to_vec(&serde_json::json!([
            "c4-source-proof-v1",
            self.identity.profile_id,
            self.identity.backend_id,
            self.identity.session_id,
            self.identity.branch_id,
            self.workspace,
            self.persona,
            self.history_floor,
            self.history_revision,
            self.declaration,
            self.fact_revision,
            self.forget_floor,
            row.event,
            row.branch,
            row.row_id,
            row.sequence,
            row.original,
            sha256_digest(excerpt.as_bytes()),
        ]))
        .expect("C4 proof claims are serializable")
    }

    pub(super) fn sign(&self, key: &[u8; 32], source: &Source<'_>, excerpt: &str) -> String {
        let tag = hmac(key, &self.message(source, excerpt));
        let hex: String = tag.iter().map(|byte| format!("{byte:02x}")).collect();
        format!(
            "{}.{}.{}.{}",
            source.row_id, source.sequence, source.original, hex
        )
    }

    pub(super) fn verifies(
        &self,
        key: &[u8; 32],
        source: &Source<'_>,
        excerpt: &str,
        tag: &[u8; 32],
    ) -> bool {
        self.contains(source.row_id)
            && hmac(key, &self.message(source, excerpt))
                .iter()
                .zip(tag)
                .fold(0u8, |seen, (left, right)| seen | (left ^ right))
                == 0
    }
}

#[derive(PartialEq, Eq)]
pub(super) struct Source<'a> {
    pub event: &'a str,
    pub branch: &'a str,
    pub row_id: i64,
    pub sequence: u64,
    pub original: &'a str,
}

pub(super) fn unpack<'a>(
    proof: &'a str,
    event: &'a str,
    branch: &'a str,
) -> Option<(Source<'a>, [u8; 32])> {
    let mut parts = proof.splitn(4, '.');
    let row_id = positive_decimal(parts.next()?)?.parse().ok()?;
    let sequence = positive_decimal(parts.next()?)?.parse().ok()?;
    let original = parts.next()?;
    let raw_tag = parts.next()?;
    if !is_digest(original)
        || raw_tag.len() != 64
        || !raw_tag
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
    {
        return None;
    }
    let mut tag = [0; 32];
    for (i, byte) in tag.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&raw_tag[i * 2..i * 2 + 2], 16).ok()?;
    }
    Some((
        Source {
            event,
            branch,
            row_id,
            sequence,
            original,
        },
        tag,
    ))
}

fn positive_decimal(raw: &str) -> Option<&str> {
    (matches!(raw.as_bytes().first(), Some(b'1'..=b'9'))
        && raw.bytes().all(|byte| byte.is_ascii_digit()))
    .then_some(raw)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn hmac_matches_rfc_4231_case_one() {
        let mut key = [0; 32];
        key[..20].fill(0x0b);
        let hex: String = hmac(&key, b"Hi There")
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect();
        assert_eq!(
            hex,
            "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
        );
    }

    #[test]
    fn proof_rejects_noncanonical_wire_encodings() {
        let digest = sha256_digest(b"original");
        let tag = "ab".repeat(32);
        let valid = format!("1.2.{digest}.{tag}");
        assert!(unpack(&valid, "event", "branch").is_some());
        for bad_row in [
            "",
            "0",
            "01",
            "+1",
            "-1",
            "１",
            " 1",
            "1 ",
            "9223372036854775808",
        ] {
            assert!(unpack(&format!("{bad_row}.2.{digest}.{tag}"), "event", "branch").is_none());
        }
        for bad_sequence in [
            "",
            "0",
            "02",
            "+2",
            "-2",
            "２",
            " 2",
            "2 ",
            "18446744073709551616",
        ] {
            assert!(unpack(
                &format!("1.{bad_sequence}.{digest}.{tag}"),
                "event",
                "branch"
            )
            .is_none());
        }
        for bad_tag in [
            String::new(),
            tag[..62].to_owned(),
            format!("{tag}ab"),
            tag.to_uppercase(),
            format!("+b{}", &tag[2..]),
            format!("é{}", &tag[2..]),
            format!(" g{}", &tag[2..]),
            format!("{tag}.extra"),
        ] {
            assert!(unpack(&format!("1.2.{digest}.{bad_tag}"), "event", "branch").is_none());
        }
        assert!(unpack(
            &format!("1.2.{}.{tag}", digest.to_uppercase()),
            "event",
            "branch"
        )
        .is_none());
    }

    fn temp_blob_store(label: &str) -> (BlobStore, std::path::PathBuf) {
        let root = std::env::temp_dir().join(format!(
            "pet-c4-excerpt-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        (BlobStore::open(&root).expect("blob store opens"), root)
    }

    fn reference(blob: &pet_kernel::BlobRef) -> Value {
        serde_json::to_value(blob).expect("blob reference serializes")
    }

    #[test]
    fn a_registered_reference_is_verified_by_one_bounded_read() {
        let (blobs, root) = temp_blob_store("verified");
        let blob = blobs.put("原样正文🙂".as_bytes()).expect("blob lands");
        assert_eq!(
            read_excerpt(&blobs, &reference(&blob)),
            ExcerptRead::Verified("原样正文🙂".into())
        );
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn a_normal_eof_that_disagrees_is_a_hard_mismatch() {
        let (blobs, root) = temp_blob_store("mismatch");
        let blob = blobs.put(b"registered original").expect("blob lands");
        let path = blobs.path_for(&blob.digest).expect("digest path");
        let original = std::fs::read(&path).expect("read original");

        let mut changed = original.clone();
        changed[0] ^= 0x01;
        std::fs::write(&path, &changed).expect("same-length damage");
        assert_eq!(
            read_excerpt(&blobs, &reference(&blob)),
            ExcerptRead::Mismatch
        );

        std::fs::write(&path, &original[..original.len() - 1]).expect("truncated");
        assert_eq!(
            read_excerpt(&blobs, &reference(&blob)),
            ExcerptRead::Mismatch
        );

        let mut extended = original.clone();
        extended.push(b'!');
        std::fs::write(&path, &extended).expect("one byte too long");
        assert_eq!(
            read_excerpt(&blobs, &reference(&blob)),
            ExcerptRead::Mismatch
        );

        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn an_unreadable_file_is_unavailable_not_evidence() {
        let (blobs, root) = temp_blob_store("unavailable");
        let blob = blobs.put(b"registered original").expect("blob lands");
        let path = blobs.path_for(&blob.digest).expect("digest path");
        std::fs::remove_file(&path).expect("remove bytes");
        assert_eq!(
            read_excerpt(&blobs, &reference(&blob)),
            ExcerptRead::Unavailable
        );
        let _ = std::fs::remove_dir_all(root);
    }

    struct PrefixThenError {
        prefix: Vec<u8>,
        at: usize,
    }

    impl Read for PrefixThenError {
        fn read(&mut self, output: &mut [u8]) -> std::io::Result<usize> {
            if self.at < self.prefix.len() {
                let take = (self.prefix.len() - self.at).min(output.len());
                output[..take].copy_from_slice(&self.prefix[self.at..self.at + take]);
                self.at += take;
                return Ok(take);
            }
            Err(std::io::Error::other(
                "injected read failure after a prefix",
            ))
        }
    }

    #[test]
    fn a_read_that_fails_after_a_prefix_is_unavailable_not_evidence() {
        let reader = PrefixThenError {
            prefix: b"partial".to_vec(),
            at: 0,
        };
        assert_eq!(
            read_bounded(reader, 16, &sha256_digest(b"the expected bytes")),
            ExcerptRead::Unavailable
        );
    }

    #[test]
    fn a_reference_that_is_not_text_evidence_is_unusable() {
        let (blobs, root) = temp_blob_store("unusable");
        assert_eq!(
            read_excerpt(
                &blobs,
                &json!({"digest": "sha256:not-hex", "totalBytes": 3})
            ),
            ExcerptRead::Unusable
        );
        assert_eq!(
            read_excerpt(&blobs, &json!({"digest": "sha256:00", "totalBytes": 0})),
            ExcerptRead::Unusable
        );
        let mut oversize = reference(&blobs.put(b"x").expect("blob lands"));
        oversize["totalBytes"] = json!(MAX_ORIGINAL_BYTES + 1);
        assert_eq!(read_excerpt(&blobs, &oversize), ExcerptRead::Unusable);

        let invalid = blobs.put(&[0xff, 0xfe, 0xfd]).expect("blob lands");
        assert_eq!(
            read_excerpt(&blobs, &reference(&invalid)),
            ExcerptRead::Unusable
        );
        let blank = blobs.put(b"   ").expect("blob lands");
        assert_eq!(
            read_excerpt(&blobs, &reference(&blank)),
            ExcerptRead::Unusable
        );
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn proof_verifier_checks_every_byte_of_the_full_tag() {
        let identity = Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:main",
        );
        let scope = Scope {
            identity: &identity,
            workspace: "workspace",
            persona: "assistant",
            history_floor: 0,
            history_revision: 0,
            declaration: None,
            fact_revision: 0,
            forget_floor: 0,
        };
        let digest = sha256_digest(b"original");
        let source = Source {
            event: "event",
            branch: "branch:main",
            row_id: 1,
            sequence: 2,
            original: &digest,
        };
        let key = [42; 32];
        let proof = scope.sign(&key, &source, "original");
        let (claims, tag) = unpack(&proof, source.event, source.branch).unwrap();
        assert!(scope.verifies(&key, &claims, "original", &tag));
        for index in 0..tag.len() {
            let mut mutated = tag;
            mutated[index] ^= 1;
            assert!(
                !scope.verifies(&key, &claims, "original", &mutated),
                "tag byte {index}"
            );
        }
    }
}

/// What one bounded read of a registered `userTextRef` actually established.
///
/// The distinction is the whole point of the classification: only [`ExcerptRead::Mismatch`]
/// is byte evidence about the source. A reference the store cannot open or finish reading
/// is [`ExcerptRead::Unavailable`] — the same bytes may answer on the next attempt, so a
/// permanent refusal must not be inferred from it. A reference that is not usable evidence
/// at all (bad shape, over budget, not UTF-8, blank) is [`ExcerptRead::Unusable`].
#[derive(Debug, PartialEq, Eq)]
pub(super) enum ExcerptRead {
    /// The registered reference was read and its bytes match size and digest.
    Verified(String),
    /// The bounded read proved the bytes differ from the registered reference: either it
    /// reached EOF short of the declaration, or it successfully read the declared length
    /// plus one byte (which is already enough to prove "too long").
    Mismatch,
    /// The file could not be opened, or the read ended in an error (possibly after a
    /// prefix). No conclusion is drawn about the bytes.
    Unavailable,
    /// The reference itself cannot be used as byte evidence.
    Unusable,
}

/// The one bounded read every C4 observation point uses.
pub(super) fn read_excerpt(blobs: &BlobStore, reference: &Value) -> ExcerptRead {
    let Some(size) = reference["totalBytes"]
        .as_u64()
        .filter(|size| (1..=MAX_ORIGINAL_BYTES).contains(size))
    else {
        return ExcerptRead::Unusable;
    };
    let Some(digest) = reference["digest"].as_str() else {
        return ExcerptRead::Unusable;
    };
    let Ok(path) = blobs.path_for(digest) else {
        return ExcerptRead::Unusable;
    };
    let Ok(file) = std::fs::File::open(path) else {
        return ExcerptRead::Unavailable;
    };
    read_bounded(file.take(size + 1), size, digest)
}

/// Classify up to `size + 1` bytes from any reader.
///
/// `take(size + 1)` makes one extra byte enough to prove "too long"; a short `Ok` read is
/// EOF, while an `Err` (even after a prefix) means the read did not finish and nothing is
/// concluded about the bytes.
fn read_bounded(mut reader: impl Read, size: u64, digest: &str) -> ExcerptRead {
    let mut bytes = Vec::new();
    if reader.read_to_end(&mut bytes).is_err() {
        return ExcerptRead::Unavailable;
    }
    if bytes.len() as u64 != size || sha256_digest(&bytes) != digest {
        return ExcerptRead::Mismatch;
    }
    let Ok(original) = std::str::from_utf8(&bytes) else {
        return ExcerptRead::Unusable;
    };
    if original.trim().is_empty() {
        return ExcerptRead::Unusable;
    }
    let mut chars = original.chars();
    let mut excerpt: String = chars.by_ref().take(EXCERPT_CHARS).collect();
    if chars.next().is_some() {
        excerpt.push('…');
    }
    ExcerptRead::Verified(excerpt)
}
