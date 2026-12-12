pub(crate) fn suffix(namespaced: &str) -> &str {
    namespaced
        .split_once(':')
        .map_or(namespaced, |(_, rest)| rest)
}
