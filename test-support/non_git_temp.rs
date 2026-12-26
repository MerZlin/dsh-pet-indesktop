use std::path::{Path, PathBuf};

/// Creates a fresh test root that does not sit inside any Git work tree.
///
/// The OS temp directory is used as-is when no `.git` entry exists in its ancestry.
/// Otherwise the base becomes the parent of the outermost repository root found by
/// walking the canonicalized temp path. The created root is checked again before it
/// is returned; failures panic with the paths involved. Callers own cleanup.
pub fn create_root(name: &str, with_workspace: bool) -> PathBuf {
    let temp = std::env::temp_dir();
    let canonical_temp = std::fs::canonicalize(&temp).unwrap_or_else(|error| {
        panic!(
            "could not resolve temp directory {}: {error}",
            temp.display()
        )
    });
    let base = match outermost_repository_root(&canonical_temp) {
        Some(repo) => match repo.parent() {
            Some(parent) => strip_verbatim_prefix(parent.to_path_buf()),
            None => temp.clone(),
        },
        None => temp.clone(),
    };
    let root = base.join(name);
    let _ = std::fs::remove_dir_all(&root);
    let target = if with_workspace {
        root.join("workspace")
    } else {
        root.clone()
    };
    std::fs::create_dir_all(&target).unwrap_or_else(|error| {
        panic!(
            "could not create test temp root {} (temp {}): {error}",
            root.display(),
            temp.display()
        )
    });
    let canonical_root = std::fs::canonicalize(&root).unwrap_or_else(|error| {
        panic!(
            "could not verify test temp root {}: {error}",
            root.display()
        )
    });
    if let Some(repo) = outermost_repository_root(&canonical_root) {
        let _ = std::fs::remove_dir_all(&root);
        panic!(
            "test temp root {} is inside git work tree {} (temp was {})",
            root.display(),
            repo.display(),
            temp.display()
        );
    }
    root
}

fn outermost_repository_root(canonical: &Path) -> Option<PathBuf> {
    canonical
        .ancestors()
        .filter(|ancestor| {
            let dot_git = ancestor.join(".git");
            dot_git.is_file() || dot_git.is_dir()
        })
        .last()
        .map(Path::to_path_buf)
}

#[cfg(windows)]
fn strip_verbatim_prefix(path: PathBuf) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(rest) = text.strip_prefix(r"\\?\UNC\") {
        return PathBuf::from(format!(r"\\{rest}"));
    }
    if let Some(rest) = text.strip_prefix(r"\\?\") {
        return PathBuf::from(rest);
    }
    path
}

#[cfg(not(windows))]
fn strip_verbatim_prefix(path: PathBuf) -> PathBuf {
    path
}
