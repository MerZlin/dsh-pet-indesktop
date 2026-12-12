pub(super) fn positional_regex_anchor(program: &str, args: &[String]) -> Option<usize> {
    let name = program.rsplit(['/', '\\']).next()?.to_ascii_lowercase();
    if !matches!(name.as_str(), "findstr" | "findstr.exe") {
        return None;
    }

    let mut regex = false;
    for (index, arg) in args.iter().enumerate() {
        match arg.to_ascii_lowercase().as_str() {
            "/r" => regex = true,
            "/l" => regex = false,
            "/b" | "/e" | "/i" | "/x" | "/v" | "/n" | "/m" | "/o" | "/p" => {}
            "^" if regex => {
                let files = &args[index + 1..];
                return (!files.is_empty()
                    && files
                        .iter()
                        .all(|file| !file.is_empty() && !file.starts_with('/')))
                .then_some(index);
            }
            // Value-bearing switches (/C:, /G:, /F:, etc.) can change the role of
            // positional operands. Only the simple positional search has an exemption.
            _ => return None,
        }
    }
    None
}
