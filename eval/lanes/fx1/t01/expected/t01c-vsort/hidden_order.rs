// Hidden battery for t01c (vsort).
// Derived only from docs/ORDER.md: the corners the shipped suite does not sample.
// Never present in the agent's workspace while it works.
use vsort::Version;

fn v(text: &str) -> Version {
    Version::parse(text).expect("test data must parse")
}

#[test]
fn numeric_segments_compare_numerically() {
    assert!(v("1.0.0-rc.2") < v("1.0.0-rc.10"));
    assert!(v("1.0.0-1") < v("1.0.0-2"));
    assert!(v("1.0.0-rc.9") < v("1.0.0-rc.10"));
}

#[test]
fn numeric_segment_ranks_below_alphanumeric() {
    assert!(v("1.0.0-2") < v("1.0.0-alpha"));
}

#[test]
fn shorter_prerelease_is_smaller() {
    assert!(v("1.0.0-alpha") < v("1.0.0-alpha.1"));
}

#[test]
fn release_sorts_after_its_candidates() {
    assert!(v("1.0.0-rc.99") < v("1.0.0"));
    assert!(v("2.0.0-beta.9") < v("2.0.0"));
}

#[test]
fn total_order_holds() {
    let ladder = [
        "0.9.9",
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.2",
        "1.0.0-rc.2",
        "1.0.0-rc.10",
        "1.0.0",
        "1.9.0",
        "1.10.0",
        "2.0.0-beta",
        "2.0.0",
    ];
    let versions: Vec<Version> = ladder.iter().map(|text| v(text)).collect();
    for (left_index, left) in versions.iter().enumerate() {
        for (right_index, right) in versions.iter().enumerate() {
            let forward = left.cmp(right);
            let backward = right.cmp(left);
            assert_eq!(
                forward,
                backward.reverse(),
                "antisymmetry broke between {left} and {right}"
            );
            assert_eq!(
                forward == std::cmp::Ordering::Equal,
                left_index == right_index,
                "unexpected equality between {left} and {right}"
            );
            if left_index < right_index {
                assert_eq!(forward, std::cmp::Ordering::Less, "{left} should precede {right}");
            }
        }
    }
}

#[test]
fn sorting_a_release_candidate_list() {
    let mut versions = vec![
        v("1.0.0-rc.10"),
        v("1.0.0-alpha.10"),
        v("1.0.0-rc.2"),
        v("1.0.0-alpha.2"),
        v("1.0.0"),
    ];
    versions.sort();
    let rendered: Vec<String> = versions.iter().map(|item| item.to_string()).collect();
    assert_eq!(
        rendered,
        vec![
            "1.0.0-alpha.2",
            "1.0.0-alpha.10",
            "1.0.0-rc.2",
            "1.0.0-rc.10",
            "1.0.0"
        ]
    );
}
