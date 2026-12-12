//! The workspace's scratchpad region: where a tool's complete output can be read back.
//!
//! The guide's §10.4.1 splits the files a turn touches into four regions, and one of them is
//! the scratchpad — the place an agent writes intermediate products that are its own business
//! rather than the user's deliverable. This build had the other three (the workspace itself,
//! the private state store, the content-addressed blob store) and not that one, which is why
//! `exec.run`'s complete output could be recovered **only** through the blob store the model
//! never sees a path to: a content-addressed reference is clickable for the loop and useless to
//! the model, so the middle of a truncated answer could not be read back at all and the only
//! way to see it again was to run the command a second time — side effects and all.
//!
//! What is here, and what is deliberately bounded:
//!
//! * **one dot directory, under the workspace.** `<workspace>/.pet-scratch/tool-output/`. It
//!   is inside the workspace, so `fs.read` reaches it through the fence it already has: no
//!   tool special-cases this path, and no second reader had to be invented.
//! * **content-addressed names.** `<sha256-first-16-hex>.log`. The same output lands at the
//!   same path, so a command run twice does not leave two copies of one answer.
//! * **a retention policy, not a landfill.** A file is dropped when it is older than
//!   [`SCRATCH_RETENTION`], and the region is held under a per-file, a total-byte and a
//!   file-count ceiling. What the policy drops is *named* in the answer
//!   ([`Landed::dropped`]) — a silent eviction would leave a model pointing `fs.read` at a
//!   path that is no longer there.
//! * **nothing that is not ours.** Only regular files whose names match
//!   `<16 hex>.log` are ever considered; every other path — a user's own notes inside
//!   `.pet-scratch`, a directory, a file in `.pet-scratch` outside `tool-output` — is left
//!   exactly where it is. And a file this *process* landed is never pruned for age: the
//!   answer that named it may still be in flight.
//! * **bounded anyway.** Age alone cannot bound a single long session, so the region also has
//!   a total-byte ceiling and a file ceiling, and those apply to every file — the oldest goes
//!   first, and the one just landed is never the one dropped. Being bounded is not optional;
//!   a region that grows until the disk says stop is the landfill this module exists to avoid.

use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, SystemTime};

use pet_kernel::canonical::sha256_digest;

/// The one dot directory this module owns at the top of the workspace.
pub(crate) const SCRATCH_DIR: &str = ".pet-scratch";

/// The subdirectory of it that holds tool output. A second region (say, a tool's intermediate
/// downloads) would get its own subdirectory rather than mixing into this one.
pub(crate) const TOOL_OUTPUT_DIR: &str = "tool-output";

/// How long a landed file is kept. The point of the region is "the answer you just read is
/// still readable", not "keep every run of this session forever".
pub(crate) const SCRATCH_RETENTION: Duration = Duration::from_secs(24 * 60 * 60);

/// The most one file may weigh.
///
/// The largest thing landed here is `exec.run`'s recorded body, which is bounded by its own
/// recorded ceiling (2 MiB) plus the inline budget; 4 MiB is that ceiling with room to spare,
/// and a file above it is refused and *said to be refused* rather than cut — a cut file under
/// a digest name would be a file whose name does not describe its bytes.
pub(crate) const SCRATCH_MAX_FILE_BYTES: u64 = 4 * 1024 * 1024;

/// The most the whole region may weigh, across processes.
pub(crate) const SCRATCH_MAX_TOTAL_BYTES: u64 = 32 * 1024 * 1024;

/// The most files the region may hold.
pub(crate) const SCRATCH_MAX_FILES: usize = 64;

/// How many hexadecimal characters of the digest name a file.
const NAME_HEX_CHARS: usize = 16;

const ENTRY_SUFFIX: &str = ".log";

/// The ceilings a landing runs under. Separate from the constants so a test can try the
/// policy on a region small enough to build in one call — the numbers above are what runs.
#[derive(Clone, Copy, Debug)]
pub(crate) struct ScratchLimits {
    pub retention: Duration,
    pub max_file_bytes: u64,
    pub max_total_bytes: u64,
    pub max_files: usize,
}

impl Default for ScratchLimits {
    fn default() -> ScratchLimits {
        ScratchLimits {
            retention: SCRATCH_RETENTION,
            max_file_bytes: SCRATCH_MAX_FILE_BYTES,
            max_total_bytes: SCRATCH_MAX_TOTAL_BYTES,
            max_files: SCRATCH_MAX_FILES,
        }
    }
}

/// One landed file, as the answer describes it.
#[derive(Clone, Debug)]
pub(crate) struct Landed {
    /// The absolute, forward-slashed path — the form `fs.read` takes as written.
    pub path: String,
    pub bytes: u64,
    pub sha256: String,
    /// The files the retention policy removed while landing this one, by path. Named so the
    /// answer can say what it cost instead of quietly having done it.
    pub dropped: Vec<String>,
    /// Set when the region could not be brought back under its ceiling: everything droppable was
    /// dropped and the freshly landed file alone already exceeds it. The excess is stated, not
    /// hidden — a region that quietly grew past its own numbers would not be bounded at all.
    pub over_ceiling: Option<String>,
}

/// Why a landing did not happen. Always a fact the answer can repeat verbatim: a caller that
/// swallowed one would leave a model with a cursor and no file.
#[derive(Clone, Debug)]
pub(crate) struct ScratchRefusal {
    pub reason: String,
}

/// Lands `bytes` as this workspace's tool output and says where it is.
pub(crate) fn land_tool_output(workspace: &str, bytes: &[u8]) -> Result<Landed, ScratchRefusal> {
    land(
        workspace,
        bytes,
        &ScratchLimits::default(),
        SystemTime::now(),
    )
}

/// The directory this module owns, as a path on this machine.
pub(crate) fn output_dir(workspace: &str) -> PathBuf {
    Path::new(&pet_kernel::paths::native_path(workspace))
        .join(SCRATCH_DIR)
        .join(TOOL_OUTPUT_DIR)
}

/// Landing under an explicit clock and ceiling set.
///
/// `now` is a parameter rather than `SystemTime::now()` inside so the retention rule is
/// testable without moving a file's mtime: a test that wants "yesterday" only has to say so.
fn land(
    workspace: &str,
    bytes: &[u8],
    limits: &ScratchLimits,
    now: SystemTime,
) -> Result<Landed, ScratchRefusal> {
    if bytes.len() as u64 > limits.max_file_bytes {
        return Err(ScratchRefusal {
            reason: format!(
                "the complete output is {} byte(s), above the scratchpad's {}-byte per-file \
                 ceiling, so nothing was landed: a file cut to fit under a content-addressed \
                 name would be a file whose name does not describe its bytes",
                bytes.len(),
                limits.max_file_bytes
            ),
        });
    }
    let directory = output_dir(workspace);
    std::fs::create_dir_all(&directory).map_err(|error| ScratchRefusal {
        reason: format!(
            "the scratchpad directory {} could not be created: {error}",
            pet_kernel::paths::display_path(&directory)
        ),
    })?;
    let digest = sha256_digest(bytes);
    let name = entry_name(&digest);
    let mut dropped = Vec::new();

    // (1) Age, before the new file is written: what is expired and not ours to keep is
    // removed first, so a full region makes room for this answer rather than for the next.
    for entry in collect(&directory) {
        if is_produced_by_this_process(&entry.name) {
            continue;
        }
        if expired(&entry, limits, now) && std::fs::remove_file(&entry.path).is_ok() {
            dropped.push(pet_kernel::paths::display_path(&entry.path));
        }
    }

    let path = directory.join(&name);
    std::fs::write(&path, bytes).map_err(|error| ScratchRefusal {
        reason: format!(
            "the complete output could not be written to {}: {error}",
            pet_kernel::paths::display_path(&path)
        ),
    })?;
    remember(&name);

    // (2) Ceilings, after the write: the region now holds this answer, and what has to go to
    // stay inside the ceiling is the oldest file — the one just written is never the one
    // dropped, because the answer being composed is the one that points at it.
    let mut over_ceiling = None;
    let mut entries = collect(&directory);
    let mut total: u64 = entries.iter().map(|entry| entry.bytes).sum();
    entries.sort_by_key(|entry| entry.modified);
    let mut index = 0;
    while entries.len() > limits.max_files || total > limits.max_total_bytes {
        let Some(entry) = entries.get(index) else {
            over_ceiling = Some(format!(
                "the scratchpad holds {} file(s) / {} byte(s), above its ceiling of {} file(s) \
                 / {} byte(s), and what is left is the file this answer points at",
                entries.len(),
                total,
                limits.max_files,
                limits.max_total_bytes
            ));
            break;
        };
        if entry.name == name {
            index += 1;
            continue;
        }
        if std::fs::remove_file(&entry.path).is_ok() {
            total = total.saturating_sub(entry.bytes);
            dropped.push(pet_kernel::paths::display_path(&entry.path));
            entries.remove(index);
        } else {
            index += 1;
        }
    }

    Ok(Landed {
        path: pet_kernel::paths::display_path(&path),
        bytes: bytes.len() as u64,
        sha256: digest,
        dropped,
        over_ceiling,
    })
}

/// The name a landed file gets: the first [`NAME_HEX_CHARS`] hexadecimal characters of its
/// digest, so the same bytes always land at the same path.
fn entry_name(digest: &str) -> String {
    let hex = digest.rsplit(':').next().unwrap_or(digest);
    let head: String = hex.chars().take(NAME_HEX_CHARS).collect();
    format!("{head}{ENTRY_SUFFIX}")
}

/// Whether `name` is a name this module produced.
///
/// This is the whole "do not touch what is not ours" rule: a file that does not look like one
/// of ours is never read, never pruned and never counted, whether it sits in `tool-output` or
/// anywhere else in the workspace.
fn is_our_name(name: &str) -> bool {
    let Some(head) = name.strip_suffix(ENTRY_SUFFIX) else {
        return false;
    };
    head.len() == NAME_HEX_CHARS
        && head
            .chars()
            .all(|character| character.is_ascii_digit() || ('a'..='f').contains(&character))
}

struct Entry {
    name: String,
    path: PathBuf,
    bytes: u64,
    modified: SystemTime,
}

/// The files in the region that are ours, and only those.
fn collect(directory: &Path) -> Vec<Entry> {
    let Ok(read) = std::fs::read_dir(directory) else {
        return Vec::new();
    };
    let mut entries = Vec::new();
    for entry in read.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if !is_our_name(&name) {
            continue;
        }
        let Ok(metadata) = entry.metadata() else {
            continue;
        };
        if !metadata.is_file() {
            continue;
        }
        entries.push(Entry {
            name,
            path: entry.path(),
            bytes: metadata.len(),
            modified: metadata.modified().unwrap_or(SystemTime::UNIX_EPOCH),
        });
    }
    entries
}

fn expired(entry: &Entry, limits: &ScratchLimits, now: SystemTime) -> bool {
    match now.duration_since(entry.modified) {
        Ok(age) => age > limits.retention,
        // A file stamped in the future (a clock that moved back) is not expired: "old" is a
        // claim about the clock, and the clock cannot make it here.
        Err(_) => false,
    }
}

/// The names this process landed. A file in here is not pruned for **age**: the answer that
/// named it may be in flight, and deleting it because a clock moved would be a promise this
/// build made and then broke. The byte and file ceilings still apply to it — being bounded is
/// not optional — but the answer being composed is always the last one dropped.
fn produced() -> &'static Mutex<Vec<String>> {
    static PRODUCED: OnceLock<Mutex<Vec<String>>> = OnceLock::new();
    PRODUCED.get_or_init(|| Mutex::new(Vec::new()))
}

fn remember(name: &str) {
    if let Ok(mut produced) = produced().lock() {
        if !produced.iter().any(|held| held == name) {
            produced.push(name.to_string());
        }
    }
}

fn is_produced_by_this_process(name: &str) -> bool {
    produced()
        .lock()
        .map(|produced| produced.iter().any(|held| held == name))
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn workspace(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "pet-tools-scratch-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("workspace");
        dir
    }

    fn display(path: &Path) -> String {
        pet_kernel::paths::display_path(path)
    }

    /// The region is one dot directory under the workspace, its files are named after their
    /// content, and the answer's path is the file it wrote.
    #[test]
    fn a_landed_file_sits_in_the_one_dot_directory_and_is_named_after_its_bytes() {
        let root = workspace("land");
        let bytes = b"the complete output of one command\n";
        let landed = land_tool_output(&display(&root), bytes).expect("landed");

        let expected = root
            .join(SCRATCH_DIR)
            .join(TOOL_OUTPUT_DIR)
            .join(entry_name(&sha256_digest(bytes)));
        assert_eq!(landed.path, display(&expected), "the answer names the file");
        assert_eq!(
            std::fs::read(&expected).expect("the file is there"),
            bytes,
            "the file holds exactly the bytes it was landed with"
        );
        assert_eq!(landed.bytes, bytes.len() as u64);
        assert_eq!(
            landed.sha256,
            sha256_digest(bytes),
            "the digest describes the file, so a reader can check it"
        );
        // The whole dot directory is the point: nothing else at the top of the workspace.
        let top: Vec<String> = std::fs::read_dir(&root)
            .expect("workspace")
            .flatten()
            .map(|entry| entry.file_name().to_string_lossy().to_string())
            .collect();
        assert_eq!(top, vec![SCRATCH_DIR.to_string()], "{top:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The same bytes land at the same path: a command run twice does not grow the region.
    #[test]
    fn landing_the_same_bytes_twice_leaves_one_file() {
        let root = workspace("same");
        let bytes = vec![b'x'; 4096];
        let first = land_tool_output(&display(&root), &bytes).expect("first");
        let second = land_tool_output(&display(&root), &bytes).expect("second");
        assert_eq!(first.path, second.path);
        let files = collect(&output_dir(&display(&root)));
        assert_eq!(
            files.len(),
            1,
            "{:?}",
            files.iter().map(|f| &f.name).collect::<Vec<_>>()
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// Retention is about the clock and about who wrote the file: an expired file from an
    /// earlier process is dropped and named, an expired file this process landed is kept.
    #[test]
    fn age_drops_another_process_file_and_names_it_while_keeping_our_own() {
        let root = workspace("age");
        let workspace_text = display(&root);
        let limits = ScratchLimits::default();

        // A file that looks like an earlier process's landing, two days old.
        let directory = output_dir(&workspace_text);
        std::fs::create_dir_all(&directory).expect("region");
        let old = directory.join("0123456789abcdef.log");
        std::fs::write(&old, b"yesterday").expect("old file");

        // And one of ours, which the same clock must leave alone.
        let mine = land(workspace_text.as_str(), b"mine", &limits, SystemTime::now())
            .expect("landed")
            .path;

        let landed = land(
            &workspace_text,
            b"today",
            &limits,
            SystemTime::now() + SCRATCH_RETENTION + Duration::from_secs(60),
        )
        .expect("landed");
        assert!(
            !old.exists(),
            "an expired file another process wrote is dropped"
        );
        assert_eq!(
            landed.dropped,
            vec![display(&old)],
            "and the answer says which file it dropped"
        );
        assert!(
            Path::new(&mine).exists(),
            "a file this process landed is not dropped for age: an answer may still point at it"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// Nothing that is not one of our files is read, counted or removed — inside the region,
    /// beside it, or one level up.
    #[test]
    fn paths_that_are_not_ours_are_never_touched() {
        let root = workspace("strangers");
        let workspace_text = display(&root);
        let limits = ScratchLimits {
            // Everything the policy meets looks expired under these numbers.
            retention: Duration::from_secs(0),
            ..ScratchLimits::default()
        };
        let directory = output_dir(&workspace_text);
        std::fs::create_dir_all(&directory).expect("region");
        // A user's own file inside our directory, a directory that looks like a file, a file
        // beside the region, and a file with our suffix but the wrong stem.
        let user_file = directory.join("notes.txt");
        std::fs::write(&user_file, b"my own notes").expect("user file");
        let wrong_stem = directory.join("screenshot.log");
        std::fs::write(&wrong_stem, b"a log of mine").expect("wrong stem");
        let upper = directory.join("0123456789ABCDEF.log");
        std::fs::write(&upper, b"upper case hex is not ours").expect("upper");
        let beside = root.join(SCRATCH_DIR).join("keep.md");
        std::fs::write(&beside, b"beside the region").expect("beside");
        let outside = root.join("user-deliverable.txt");
        std::fs::write(&outside, b"the user's work").expect("outside");

        let landed =
            land(&workspace_text, b"run output", &limits, SystemTime::now()).expect("landed");
        assert!(landed.dropped.is_empty(), "{:?}", landed.dropped);
        for kept in [&user_file, &wrong_stem, &upper, &beside, &outside] {
            assert!(
                kept.exists(),
                "{} is not ours and must survive the policy",
                display(kept)
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The region has a ceiling, and hitting it drops the oldest file that may be dropped and
    /// says which one.
    #[test]
    fn the_ceilings_drop_the_oldest_file_and_the_answer_names_it() {
        let root = workspace("ceiling");
        let workspace_text = display(&root);
        let limits = ScratchLimits {
            retention: SCRATCH_RETENTION,
            max_file_bytes: 64,
            max_total_bytes: 100,
            max_files: 2,
        };
        std::fs::create_dir_all(output_dir(&workspace_text)).expect("region");

        // Three landings of fourty bytes each: the third cannot fit under a two-file ceiling.
        let mut paths = Vec::new();
        for (index, chunk) in [b"a".repeat(40), b"b".repeat(40), b"c".repeat(40)]
            .iter()
            .enumerate()
        {
            let landed = land(
                &workspace_text,
                chunk,
                &limits,
                SystemTime::UNIX_EPOCH + Duration::from_secs(1_000 + index as u64),
            )
            .expect("landed");
            paths.push(landed);
        }
        let last = paths.last().expect("a third landing");
        assert_eq!(
            last.dropped.len(),
            1,
            "one file had to go to stay under two: {:?}",
            last.dropped
        );
        assert_eq!(
            last.dropped[0], paths[0].path,
            "the oldest non-protected file is the one dropped"
        );
        assert!(
            Path::new(&last.path).exists(),
            "the answer's own file stays"
        );
        let files = collect(&output_dir(&workspace_text));
        assert!(files.len() <= 2, "{:?}", files.len());
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A file above the per-file ceiling is refused, and the refusal is a sentence the answer
    /// can repeat: no half-written file under a digest name.
    #[test]
    fn a_file_above_the_per_file_ceiling_is_refused_rather_than_cut() {
        let root = workspace("too-big");
        let workspace_text = display(&root);
        let limits = ScratchLimits {
            max_file_bytes: 8,
            ..ScratchLimits::default()
        };
        let refusal = land(
            &workspace_text,
            b"more than eight bytes",
            &limits,
            SystemTime::now(),
        )
        .expect_err("refused");
        assert!(
            refusal.reason.contains("per-file ceiling"),
            "{}",
            refusal.reason
        );
        assert!(
            collect(&output_dir(&workspace_text)).is_empty(),
            "a refused landing leaves nothing behind"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The names this module owns are recognisable without a directory listing: sixteen
    /// lowercase hexadecimal characters and the suffix.
    #[test]
    fn only_sixteen_lowercase_hex_characters_before_the_suffix_count_as_ours() {
        assert!(is_our_name("0123456789abcdef.log"));
        assert!(!is_our_name("0123456789ABCDEF.log"));
        assert!(!is_our_name("0123456789abcde.log"));
        assert!(!is_our_name("0123456789abcdef0.log"));
        assert!(!is_our_name("0123456789abcdef.txt"));
        assert!(!is_our_name("g123456789abcdef.log"));
        assert_eq!(
            entry_name("sha256:0123456789abcdef0123456789abcdef"),
            "0123456789abcdef.log"
        );
    }
}
