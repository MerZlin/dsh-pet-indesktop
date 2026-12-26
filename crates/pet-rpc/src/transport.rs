//! Transports: one endpoint per profile, plus a stdio bridge.
//!
//! Windows: one named-pipe *name* per profile, created uniquely (the first instance
//! carries `FILE_FLAG_FIRST_PIPE_INSTANCE`, so a second server fails) and then
//! served with as many additional instances as `maxConnections` allows, one per
//! client. The DACL is built from SDDL at creation and read back before serving:
//! only `SYSTEM` + the current user SID, never `WD`/`AU`/`BU`/`IU`/`AN`
//! (`crate::windows_pipe`).
//!
//! Unix: a `0700` directory and `0600` socket, with a stale socket removed only
//! after a liveness probe fails.

use std::sync::Arc;

use crate::server::Server;

/// Lexically normalizes a path without touching the filesystem or following symlinks.
///
/// `.` segments are dropped, `..` pops the preceding normal segment, and a `..` that
/// would climb above the root (Prefix/RootDir) is ignored rather than crossing it.
/// Prefix and RootDir components are preserved.
fn lexically_normalized(path: &std::path::Path) -> std::path::PathBuf {
    use std::path::Component;

    let mut normalized = std::path::PathBuf::new();
    for component in path.components() {
        match component {
            Component::Prefix(prefix) => normalized.push(prefix.as_os_str()),
            Component::RootDir => normalized.push(component.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                if matches!(
                    normalized.components().next_back(),
                    Some(Component::Normal(_))
                ) {
                    normalized.pop();
                }
            }
            Component::Normal(part) => normalized.push(part),
        }
    }
    normalized
}

/// The canonical text of a store root used in endpoint hashing.
///
/// The rule is fixed so other processes (the Python client included) can reproduce
/// the exact same bytes:
///
/// 1. `std::fs::canonicalize(root)` when the path exists (resolving symlinks and
///    Windows extended-length prefixes);
/// 2. otherwise `abspath` semantics — join a relative path to
///    `std::env::current_dir()` (falling back to the given path if that fails),
///    then lexically normalize `.`/`..` without resolving symlinks, preserving
///    Prefix/RootDir and never climbing past the root;
/// 3. render it as a string with every `\` replaced by `/`;
/// 4. strip a Windows extended-length prefix (`//?/` after step 3);
/// 5. lowercase the result with Unicode `.to_lowercase()`.
pub fn normalized_store_root(store_root: &std::path::Path) -> String {
    let path = match std::fs::canonicalize(store_root) {
        Ok(canonical) => canonical,
        Err(_) => {
            let absolute = if store_root.is_relative() {
                std::env::current_dir()
                    .map(|cwd| cwd.join(store_root))
                    .unwrap_or_else(|_| store_root.to_path_buf())
            } else {
                store_root.to_path_buf()
            };
            lexically_normalized(&absolute)
        }
    };
    let mut text = path.to_string_lossy().replace('\\', "/");
    if let Some(rest) = text.strip_prefix("//?/") {
        text = rest.to_string();
    }
    text.to_lowercase()
}

/// `\\.\pipe\pet-harness-<16 hex of sha256(profileId + "\n" + normalizedStoreRoot)>`.
///
/// Both the profile and the store root take part so two isolated harness instances
/// running the same profile against different stores get distinct pipes and can run
/// in parallel. The name is derived, not concatenated: no user-controlled text
/// reaches the pipe namespace (E4). See [`normalized_store_root`] for the exact root
/// normalization shared with clients.
///
/// Compatibility policy: this release upgrades the Rust `serve` and the Python client
/// together. `serve` listens only on the rooted name and deliberately creates **no
/// legacy alias** for the profile-only pipe: an older client gets an endpoint-not-found
/// failure (an explicit failure) instead of attaching to whichever store root happened
/// to own the old legacy name. Aliasing would let two roots race for one name and is
/// exactly the collision this change removes.
pub fn pipe_name_for(profile_id: &str, store_root: &std::path::Path) -> String {
    let scope = format!("{profile_id}\n{}", normalized_store_root(store_root));
    let digest = pet_kernel::canonical::sha256_hex(scope.as_bytes());
    format!("\\\\.\\pipe\\pet-harness-{}", &digest[..16])
}

/// The pre-isolation pipe name, derived from the profile id alone.
///
/// Kept only for callers that need the historical hash for diagnostics or migration
/// checks; production `serve` never listens on this name and creates no alias for it.
pub fn legacy_pipe_name_for(profile_id: &str) -> String {
    let digest = pet_kernel::canonical::sha256_hex(profile_id.as_bytes());
    format!("\\\\.\\pipe\\pet-harness-{}", &digest[..16])
}

pub fn endpoint_id_for(profile_id: &str) -> String {
    let digest = pet_kernel::canonical::sha256_hex(profile_id.as_bytes());
    format!("endpoint:{}", &digest[..16])
}

pub fn unix_socket_path_for(root: &std::path::Path, profile_id: &str) -> std::path::PathBuf {
    let digest = pet_kernel::canonical::sha256_hex(profile_id.as_bytes());
    root.join(format!("harness-{}.sock", &digest[..16]))
}

#[cfg(windows)]
pub async fn run_named_pipe(server: Arc<Server>, pipe_name: String) -> std::io::Result<()> {
    use std::collections::VecDeque;
    use std::time::Duration;

    use crate::windows_pipe;

    // Two instances are kept pending so a burst of clients (GUI + CLI + headless at
    // startup) never has to retry: one is being awaited, one is already listening.
    const PENDING_DEPTH: u64 = 2;
    let max_instances = server
        .limits()
        .max_connections
        .saturating_add(PENDING_DEPTH)
        .clamp(PENDING_DEPTH + 1, 254) as u32;
    let acl = windows_pipe::PipeAcl::for_current_user()?;
    let report = acl.report()?;
    let user_sid = windows_pipe::current_user_sid()?;
    if !report.is_narrowed_to(&user_sid) {
        // Refuse to serve a broad endpoint rather than pretend the DACL is narrow.
        return Err(std::io::Error::new(
            std::io::ErrorKind::PermissionDenied,
            format!(
                "named pipe DACL is not narrowed to SYSTEM + the current user (protected={}, aces={}, sids={:?}, forbidden={:?})",
                report.protected, report.ace_count, report.sids, report.forbidden
            ),
        ));
    }

    // Unique creation: the first instance owns the name, and a second *server*
    // fails here with ERROR_ACCESS_DENIED.
    let first = windows_pipe::create_instance(&pipe_name, true, max_instances, &acl).map_err(
        |error| {
            if windows_pipe::is_name_taken(&error) {
                std::io::Error::new(
                    std::io::ErrorKind::AlreadyExists,
                    format!(
                        "named pipe {pipe_name} is already owned by another process (a second server cannot join an endpoint)"
                    ),
                )
            } else {
                error
            }
        },
    )?;
    let mut pending: VecDeque<_> = VecDeque::new();
    pending.push_back(first);

    loop {
        while (pending.len() as u64) < PENDING_DEPTH {
            match windows_pipe::create_instance(&pipe_name, false, max_instances, &acl) {
                Ok(instance) => pending.push_back(instance),
                Err(error) if windows_pipe::is_at_capacity(&error) => break,
                Err(error) => return Err(error),
            }
        }
        let Some(instance) = pending.pop_front() else {
            // Every allowed instance is connected; wait for a client to leave.
            tokio::time::sleep(Duration::from_millis(25)).await;
            continue;
        };

        // A client that connects and vanishes before accept is not a server fault:
        // retry the same instance a few times, then replace it.
        let mut attempts = 0u32;
        loop {
            match instance.connect().await {
                Ok(()) => break,
                Err(error) if windows_pipe::is_transient_connect_error(&error) && attempts < 8 => {
                    attempts += 1;
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
                Err(error) if windows_pipe::is_transient_connect_error(&error) => break,
                Err(error) => return Err(error),
            }
        }

        let connection_server = Arc::clone(&server);
        tokio::spawn(async move {
            let _ = crate::serve_stream(connection_server, instance).await;
        });
    }
}

#[cfg(not(windows))]
pub async fn run_named_pipe(_server: Arc<Server>, pipe_name: String) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        format!("named pipes are Windows-only (requested {pipe_name})"),
    ))
}

#[cfg(unix)]
pub async fn run_unix_socket(server: Arc<Server>, path: std::path::PathBuf) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    use tokio::net::UnixListener;
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
        std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700))?;
    }
    if path.exists() {
        // Only unlink a socket nobody is listening on: an unlink of a live server
        // would orphan every attached client.
        match tokio::net::UnixStream::connect(&path).await {
            Ok(_) => {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::AddrInUse,
                    format!("{} is already served", path.display()),
                ))
            }
            Err(_) => {
                std::fs::remove_file(&path)?;
            }
        }
    }
    let listener = UnixListener::bind(&path)?;
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
    loop {
        let (stream, _peer) = listener.accept().await?;
        let server = Arc::clone(&server);
        tokio::spawn(async move {
            let _ = crate::serve_stream(server, stream).await;
        });
    }
}

#[cfg(not(unix))]
pub async fn run_unix_socket(
    _server: Arc<Server>,
    path: std::path::PathBuf,
) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        format!("unix sockets are Unix-only (requested {})", path.display()),
    ))
}

/// One connection over this process's stdin/stdout. The writer half is separate
/// so a client that stops reading does not block the reader thread.
pub async fn run_stdio(server: Arc<Server>) -> std::io::Result<()> {
    crate::server::Connection::run_public(server, tokio::io::stdin(), tokio::io::stdout()).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_endpoint_name_is_derived_from_the_profile_and_store_root() {
        let root = std::path::Path::new("C:\\Users\\Example\\Pet Store");
        let first = pipe_name_for("profile:one", root);
        let second = pipe_name_for("profile:two", root);
        assert_ne!(first, second);
        assert_ne!(
            first,
            pipe_name_for("profile:one", std::path::Path::new("D:\\Other\\Store")),
            "the same profile under another store root is another endpoint"
        );
        assert!(first.starts_with("\\\\.\\pipe\\pet-harness-"));
        let suffix = first
            .rsplit_once("pet-harness-")
            .map(|(_, suffix)| suffix)
            .unwrap_or_default();
        assert_eq!(suffix.len(), 16, "{first}");
        assert!(suffix
            .chars()
            .all(|character| character.is_ascii_hexdigit()));
        assert!(
            !first.contains("profile:one"),
            "the profile text must not leak into the name"
        );
    }

    #[test]
    fn the_store_root_is_normalized_before_hashing() {
        let expected = "c:/users/example/pet store";
        for spelling in [
            "C:\\Users\\Example\\Pet Store",
            "c:/users/example/pet store",
            "\\\\?\\C:\\Users\\Example\\Pet Store",
            "C:\\Users\\Example\\Pet Store\\..\\Pet Store",
            "C:\\Users\\Example\\.\\Pet Store",
        ] {
            assert_eq!(
                normalized_store_root(std::path::Path::new(spelling)),
                expected,
                "{spelling}"
            );
        }
        // A path that exists goes through canonicalize; two spellings of the same
        // directory still collapse to one endpoint.
        let root = std::env::temp_dir().join(format!(
            "pet-rpc-pipe-normalize-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let nested = root.join("nested");
        let child = nested.join("child");
        std::fs::create_dir_all(&child).expect("temp store root");
        let with_dot_dot = child.join("..");
        assert_eq!(
            normalized_store_root(&nested),
            normalized_store_root(&with_dot_dot)
        );
        assert_eq!(
            pipe_name_for("profile:one", &nested),
            pipe_name_for("profile:one", &with_dot_dot)
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_missing_relative_root_is_made_absolute_and_lexically_normalized() {
        let unique = format!(
            "pet-rpc-relative-target-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        );
        let relative = format!("missing-dir/../{unique}");
        // The relative path resolves to `<cwd>/<unique>`; normalizing the absolute
        // spelling of that same directory gives the same hash input.
        let absolute = std::env::current_dir()
            .expect("current directory")
            .join(&unique);
        assert_eq!(
            normalized_store_root(std::path::Path::new(&relative)),
            normalized_store_root(&absolute)
        );
        assert_eq!(
            pipe_name_for("profile:local", std::path::Path::new(&relative)),
            pipe_name_for("profile:local", &absolute)
        );
    }

    /// Fixed vector shared with Python: `sha256("profile:local\nc:/users/example/pet store")`
    /// first 16 hex digits.
    #[test]
    fn the_pipe_name_matches_the_fixed_vector() {
        let name = pipe_name_for(
            "profile:local",
            std::path::Path::new("C:\\Users\\Example\\Pet Store"),
        );
        assert_eq!(name, "\\\\.\\pipe\\pet-harness-7b9d6ca5f10a66c7");
    }

    #[test]
    fn the_legacy_pipe_name_is_the_profile_only_name() {
        let name = legacy_pipe_name_for("profile:one");
        assert!(name.starts_with("\\\\.\\pipe\\pet-harness-"));
        assert_ne!(
            name,
            pipe_name_for("profile:one", std::path::Path::new("/store/one")),
        );
    }

    #[test]
    fn the_endpoint_id_is_namespaced() {
        let id = endpoint_id_for("profile:one");
        assert!(pet_kernel::is_namespaced_id(&id), "{id}");
    }
}
