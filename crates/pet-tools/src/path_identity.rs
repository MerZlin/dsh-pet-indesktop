use pet_kernel::ports::ToolContext;

#[cfg(test)]
pub(crate) fn resolve(
    ctx: &ToolContext,
    path: &str,
) -> Result<String, pet_kernel::ports::ToolError> {
    let root = pet_kernel::paths::display_path(&ctx.workspace_root);
    pet_kernel::paths::resolve_against_workspace(&root, path).map_err(|reason| {
        pet_kernel::ports::ToolError::invalid_input(format!(
            "path is not usable as a target: {reason} (got {path:?}); the workspace root is {root}"
        ))
    })
}

#[cfg(test)]
fn compare_windows_paths(left: &str, right: &str) -> bool {
    canonicalize_windows_for_test(left) == canonicalize_windows_for_test(right)
}

pub(crate) fn key(ctx: &ToolContext, normalized: &str) -> String {
    key_with_root(&ctx.workspace_root, normalized)
}

/// The same identity as [`key`], for a caller that has the workspace root and no live
/// `ToolContext` (durable history recovery at turn start).
pub(crate) fn key_with_root(workspace_root: &std::path::Path, normalized: &str) -> String {
    let canonical = std::fs::canonicalize(normalized)
        .map(|path| pet_kernel::paths::strip_verbatim(&path.display().to_string()))
        .unwrap_or_else(|_| {
            let root = pet_kernel::paths::display_path(workspace_root);
            pet_kernel::paths::resolve_against_workspace(&root, normalized)
                .unwrap_or_else(|_| normalized.to_string())
        });
    if cfg!(windows) {
        canonical_windows(&canonical)
    } else {
        canonical
    }
}

fn canonical_windows(path: &str) -> String {
    let slashed = pet_kernel::paths::strip_verbatim(path).replace('\\', "/");
    if let Some(rest) = slashed.strip_prefix("//") {
        let mut parts = rest.split('/');
        let server = parts.next().unwrap_or_default();
        let share = parts.next().unwrap_or_default();
        let tail = parts.collect::<Vec<_>>().join("/");
        let prefix = format!("//{}/{}/", server.to_lowercase(), share.to_lowercase());
        if tail.is_empty() {
            prefix.trim_end_matches('/').to_string()
        } else {
            format!("{prefix}{}", tail.to_lowercase())
        }
    } else if slashed.len() >= 3 && slashed.as_bytes()[1] == b':' && slashed.as_bytes()[2] == b'/' {
        format!(
            "{}{}",
            slashed[..1].to_uppercase(),
            slashed[1..].to_lowercase()
        )
    } else {
        slashed.to_lowercase()
    }
}

#[cfg(test)]
fn canonicalize_windows_for_test(path: &str) -> String {
    canonical_windows(path)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{context, temp_dir};

    #[test]
    fn windows_identity_folds_drive_case_and_unc_separators() {
        assert_eq!(canonical_windows("c:\\Work\\File.txt"), "C:/work/file.txt");
        assert!(compare_windows_paths(
            "C:\\Work\\File.txt",
            "c:/work/file.TXT"
        ));
        assert!(compare_windows_paths(
            "\\\\Server\\Share\\Dir\\File.txt",
            "//server/share/dir/file.txt"
        ));
    }

    #[test]
    fn resolves_equivalent_paths_and_rejects_workspace_escape() {
        let root = temp_dir("path-identity");
        let ctx = context(&root, "operation:path");
        let absolute = pet_kernel::paths::display_path(&root.join("sub/note.txt"));
        assert_eq!(key(&ctx, "sub/note.txt"), key(&ctx, &absolute));
        assert_eq!(key(&ctx, "sub/../sub/note.txt"), key(&ctx, &absolute));
        let _ = std::fs::create_dir_all(root.join("sub"));
        std::fs::write(root.join("sub/note.txt"), "test").unwrap();
        let lexical = resolve(&ctx, "sub/../sub/note.txt").unwrap();
        let physical =
            pet_kernel::paths::display_path(&root.join("sub/note.txt").canonicalize().unwrap());
        assert_eq!(key(&ctx, &lexical), key(&ctx, &physical));
        assert!(resolve(&ctx, "../outside.txt").is_err());
        let _ = std::fs::remove_dir_all(root);
    }
}
