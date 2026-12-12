//! Path normalization `g1-pathnorm-v1` (permission.md §5, P18).
//!
//! String-level normalization only. Object identity (volume serial + file id)
//! belongs to the tool that opened the handle, and both halves are required for
//! an approval to be bound to something: a normalized string alone can be
//! re-pointed by a junction between approval and execution.

use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NormalizedPath {
    /// The form written into records and shown to the user.
    pub write_form: String,
    /// The comparison key (case folded on case-insensitive volumes).
    pub compare_key: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PathNormError {
    Empty,
    NotAbsolute,
    BackslashSeparator,
    RelativeSegment(String),
    UnresolvedVariable(String),
    TrailingDoubleSeparator,
}

impl std::fmt::Display for PathNormError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            PathNormError::Empty => write!(formatter, "path is empty"),
            PathNormError::NotAbsolute => write!(
                formatter,
                "path is not absolute (needs X:/, // or a leading /)"
            ),
            PathNormError::BackslashSeparator => {
                write!(
                    formatter,
                    "path contains a backslash; a normalized path uses '/'"
                )
            }
            PathNormError::RelativeSegment(segment) => {
                write!(formatter, "path contains the relative segment {segment:?}")
            }
            PathNormError::UnresolvedVariable(name) => {
                write!(formatter, "path contains the unresolved variable {name:?}")
            }
            PathNormError::TrailingDoubleSeparator => {
                write!(formatter, "path contains an empty segment")
            }
        }
    }
}

impl std::error::Error for PathNormError {}

/// Normalizes without touching the filesystem, so the result cannot depend on
/// whether a target happens to exist. Case folding is a parameter because the
/// volume, not the platform, decides.
pub fn normalize_path(raw: &str, case_insensitive: bool) -> Result<NormalizedPath, PathNormError> {
    if raw.trim().is_empty() {
        return Err(PathNormError::Empty);
    }
    if raw.contains('\\') {
        return Err(PathNormError::BackslashSeparator);
    }
    if let Some(variable) = find_variable(raw) {
        return Err(PathNormError::UnresolvedVariable(variable));
    }
    let (anchor, rest) = split_anchor(raw)?;
    let mut segments = Vec::new();
    for segment in rest.split('/') {
        if segment.is_empty() {
            return Err(PathNormError::TrailingDoubleSeparator);
        }
        if segment == "." || segment == ".." {
            return Err(PathNormError::RelativeSegment(segment.to_string()));
        }
        // Windows silently drops trailing dots and spaces; "a.txt." and "a.txt"
        // are the same object, so the normalized form must agree.
        let trimmed = segment.trim_end_matches(['.', ' ']);
        if trimmed.is_empty() {
            return Err(PathNormError::RelativeSegment(segment.to_string()));
        }
        segments.push(trimmed.to_string());
    }
    let write_form = format!("{anchor}{}", segments.join("/"));
    let compare_key = if case_insensitive {
        write_form.to_lowercase()
    } else {
        write_form.clone()
    };
    Ok(NormalizedPath {
        write_form,
        compare_key,
    })
}

fn split_anchor(raw: &str) -> Result<(&str, &str), PathNormError> {
    // UNC: //server/share/... — the double slash plus the server is the anchor.
    if let Some(rest) = raw.strip_prefix("//") {
        let (server, tail) = rest.split_once('/').ok_or(PathNormError::NotAbsolute)?;
        if server.is_empty() || tail.is_empty() {
            return Err(PathNormError::NotAbsolute);
        }
        let anchor_len = 2 + server.len() + 1;
        return Ok((&raw[..anchor_len], tail));
    }
    let bytes = raw.as_bytes();
    if bytes.len() >= 3 && bytes[1] == b':' && bytes[2] == b'/' {
        if !bytes[0].is_ascii_alphabetic() {
            return Err(PathNormError::NotAbsolute);
        }
        return Ok((&raw[..3], &raw[3..]));
    }
    if let Some(rest) = raw.strip_prefix('/') {
        if rest.is_empty() {
            return Ok(("/", ""));
        }
        return Ok(("/", rest));
    }
    Err(PathNormError::NotAbsolute)
}

fn find_variable(raw: &str) -> Option<String> {
    if let Some(start) = raw.find('%') {
        if let Some(end) = raw[start + 1..].find('%') {
            return Some(raw[start..start + end + 2].to_string());
        }
    }
    for marker in ["$HOME", "$TEMP", "$USERPROFILE", "${", "$("] {
        if raw.contains(marker) {
            return Some(marker.to_string());
        }
    }
    None
}

/// True when `candidate` (normalized compare key) is the root or inside it.
pub fn is_within(root_compare_key: &str, candidate_compare_key: &str) -> bool {
    if candidate_compare_key == root_compare_key {
        return true;
    }
    let mut prefix = root_compare_key.to_string();
    if !prefix.ends_with('/') {
        prefix.push('/');
    }
    candidate_compare_key.starts_with(&prefix)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn absolute_paths_normalize_to_forward_slashes() {
        let path = normalize_path("C:/work/a.txt", true).expect("normalize");
        assert_eq!(path.write_form, "C:/work/a.txt");
        assert_eq!(path.compare_key, "c:/work/a.txt");
    }

    #[test]
    fn trailing_dots_and_spaces_are_folded() {
        let dotted = normalize_path("C:/work/a.txt.", true).expect("normalize");
        let plain = normalize_path("C:/work/a.txt", true).expect("normalize");
        assert_eq!(dotted.compare_key, plain.compare_key);
        assert_ne!(dotted.compare_key, "C:/work/a.txt/.");
    }

    #[test]
    fn relative_segments_are_rejected_not_folded() {
        assert_eq!(
            normalize_path("C:/work/../etc/passwd", true),
            Err(PathNormError::RelativeSegment("..".to_string()))
        );
        assert_eq!(
            normalize_path("C:/work/./a", true),
            Err(PathNormError::RelativeSegment(".".to_string()))
        );
    }

    #[test]
    fn backslashes_variables_and_relative_paths_are_rejected() {
        assert_eq!(
            normalize_path("C:\\work\\a.txt", true),
            Err(PathNormError::BackslashSeparator)
        );
        assert!(matches!(
            normalize_path("C:/users/%TEMP%/a", true),
            Err(PathNormError::UnresolvedVariable(_))
        ));
        assert!(matches!(
            normalize_path("$HOME/a", true),
            Err(PathNormError::UnresolvedVariable(_))
        ));
        assert_eq!(
            normalize_path("work/a.txt", true),
            Err(PathNormError::NotAbsolute)
        );
        assert_eq!(normalize_path("", true), Err(PathNormError::Empty));
    }

    #[test]
    fn unc_paths_keep_their_anchor() {
        let path = normalize_path("//server/share/dir/a.txt", true).expect("normalize");
        assert_eq!(path.write_form, "//server/share/dir/a.txt");
        assert!(path.compare_key.starts_with("//server/"));
    }

    #[test]
    fn containment_respects_segment_boundaries() {
        assert!(is_within("c:/work", "c:/work/a.txt"));
        assert!(is_within("c:/work", "c:/work"));
        assert!(!is_within("c:/work", "c:/workaround/a.txt"));
        assert!(!is_within("c:/work", "c:/other"));
    }
}
