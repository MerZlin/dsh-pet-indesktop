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

/// `\\.\pipe\pet-harness-<16 hex of sha256(profileId)>`. The name is derived, not
/// concatenated: no user-controlled text reaches the pipe namespace (E4).
pub fn pipe_name_for(profile_id: &str) -> String {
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
    fn the_endpoint_name_is_derived_from_the_profile() {
        let first = pipe_name_for("profile:one");
        let second = pipe_name_for("profile:two");
        assert_ne!(first, second);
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
    fn the_endpoint_id_is_namespaced() {
        let id = endpoint_id_for("profile:one");
        assert!(pet_kernel::is_namespaced_id(&id), "{id}");
    }
}
