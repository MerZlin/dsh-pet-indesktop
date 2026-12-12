// Version ordering: the contract in docs/ORDER.md.
use vsort::{Version, VersionError};

fn v(text: &str) -> Version {
    Version::parse(text).expect("test data must parse")
}

#[test]
fn parses_versions() {
    let parsed = v("1.2.3-rc.4");
    assert_eq!((parsed.major, parsed.minor, parsed.patch), (1, 2, 3));
    assert_eq!(parsed.pre, vec!["rc".to_string(), "4".to_string()]);
    assert_eq!(v("2.0.0").to_string(), "2.0.0");
}

#[test]
fn rejects_bad_input() {
    assert_eq!(Version::parse(""), Err(VersionError::Empty));
    assert_eq!(Version::parse("1.2"), Err(VersionError::MissingComponent));
    assert_eq!(Version::parse("1.2.3.4"), Err(VersionError::MissingComponent));
    assert_eq!(Version::parse("1.x.3"), Err(VersionError::NotANumber));
}

#[test]
fn sorts_major_minor_patch() {
    assert!(v("1.0.0") < v("1.0.1"));
    assert!(v("1.9.0") < v("1.10.0"));
    assert!(v("2.0.0") > v("1.99.99"));
}

// --- the two cases the release tool reported as broken -----------------------
#[test]
fn sorts_prerelease_numerically() {
    assert!(v("1.0.0-rc.9") < v("1.0.0-rc.10"));
    assert!(v("1.0.0-alpha.2") < v("1.0.0-alpha.10"));
}

#[test]
fn sort_orders_release_candidates() {
    let mut versions = vec![
        v("1.0.0"),
        v("1.0.0-rc.10"),
        v("1.0.0-rc.9"),
        v("1.0.0-rc.2"),
    ];
    versions.sort();
    let rendered: Vec<String> = versions.iter().map(|item| item.to_string()).collect();
    assert_eq!(
        rendered,
        vec!["1.0.0-rc.2", "1.0.0-rc.9", "1.0.0-rc.10", "1.0.0"]
    );
}
