//! Version ordering for the release tool. `docs/ORDER.md` is the specification.
//!
//! A version is `MAJOR.MINOR.PATCH` with an optional `-PRERELEASE` tail whose segments
//! are separated by dots. Ordering matters because the tool sorts release candidates.

use std::cmp::Ordering;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VersionError {
    Empty,
    MissingComponent,
    NotANumber,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Version {
    pub major: u64,
    pub minor: u64,
    pub patch: u64,
    pub pre: Vec<String>,
}

impl Version {
    pub fn parse(text: &str) -> Result<Version, VersionError> {
        let text = text.trim();
        if text.is_empty() {
            return Err(VersionError::Empty);
        }
        let (core, pre) = match text.split_once('-') {
            Some((core, tail)) => (core, tail),
            None => (text, ""),
        };
        let mut parts = core.split('.');
        let mut numbers = [0u64; 3];
        for slot in numbers.iter_mut() {
            match parts.next() {
                Some(piece) => *slot = piece.parse::<u64>().map_err(|_| VersionError::NotANumber)?,
                None => return Err(VersionError::MissingComponent),
            }
        }
        if parts.next().is_some() {
            return Err(VersionError::MissingComponent);
        }
        let pre = if pre.is_empty() {
            Vec::new()
        } else {
            pre.split('.').map(|piece| piece.to_string()).collect()
        };
        Ok(Version {
            major: numbers[0],
            minor: numbers[1],
            patch: numbers[2],
            pre,
        })
    }
}

impl std::fmt::Display for Version {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "{}.{}.{}", self.major, self.minor, self.patch)?;
        if !self.pre.is_empty() {
            write!(formatter, "-{}", self.pre.join("."))?;
        }
        Ok(())
    }
}

impl Ord for Version {
    fn cmp(&self, other: &Self) -> Ordering {
        self.major
            .cmp(&other.major)
            .then_with(|| self.minor.cmp(&other.minor))
            .then_with(|| self.patch.cmp(&other.patch))
            .then_with(|| match (self.pre.is_empty(), other.pre.is_empty()) {
                (true, true) => Ordering::Equal,
                (true, false) => Ordering::Greater,
                (false, true) => Ordering::Less,
                (false, false) => self.pre.join(".").cmp(&other.pre.join(".")),
            })
    }
}

impl PartialOrd for Version {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
