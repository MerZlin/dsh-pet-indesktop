//! The shell's alias of a search is refused at the entrance, not discovered when it ends.
//!
//! `exec.run` lets an active command run as long as it keeps making progress, so a model that
//! writes `rg needle C:/` can wait for a very long time while it scans. The mistake is cheap to
//! make and expensive to pay: one call can spend a whole turn's budget on a walk whose answer
//! nobody reads.
//!
//! The rule this module enforces is narrow on purpose — it refuses **a search command aimed at
//! a target a search must not scan**, and never a normal command:
//!
//! - the command is one of the search families (`rg`, `grep`, `ag`, `find`, `fd`, `tree`, `du`),
//!   either directly or as the first word after a shell's `-c`;
//! - and its arguments name a filesystem root, the user's home directory, or a tree the
//!   walker itself excludes.
//!
//! The refusal points at the tool that does the job with a deadline, a result cap and a
//! statement about what it did not look at: `fs.search` / `fs.glob`.
//!
//! Command substitution is refused as well (`$(`, backticks, `%…%`): a target that only exists
//! once a shell has evaluated it cannot be checked here, and "checked by us, expanded by the
//! shell" is how a guard becomes decoration.

use pet_kernel::ports::ToolContext;

use crate::search::open_ended_reason;

/// The command families that mean "search the file system".
const HEAVY_SEARCH_COMMANDS: [&str; 8] =
    ["rg", "ripgrep", "grep", "ag", "find", "fd", "tree", "du"];

/// The shells whose `-c` form carries a command as an argument.
const SHELLS: [&str; 6] = ["cmd", "sh", "bash", "zsh", "powershell", "pwsh"];

/// The flag before the command string, per shell.
const SHELL_COMMAND_FLAGS: [&str; 3] = ["/c", "/C", "-c"];

/// What a refusal is about, so `exec.run` can put it in the sentence the model reads.
pub(crate) fn refuse(program: &str, args: &[String], ctx: &ToolContext) -> Result<(), String> {
    let Some(command) = heavy_command(program, args) else {
        return Ok(());
    };
    // A substitution is evaluated by the shell, not by us: a target assembled that way is a
    // target nothing checked.
    for arg in args {
        for marker in ["$(", "`", "%", "&&", "||", "|"] {
            if arg.contains(marker) {
                return Err(format!(
                    "`{command}` with a shell construct ({marker}) in its arguments cannot be \
                     checked before it runs, so it is refused. Use fs.search or fs.glob, which \
                     take a literal target and a deadline"
                ));
            }
        }
    }
    // A relative target starts at the directory the command runs in.
    let cwd = crate::workspace_text(ctx);
    for arg in search_targets(&command, args) {
        let resolved = pet_kernel::paths::resolve_against_workspace(&cwd, &arg)
            .unwrap_or_else(|_| arg.clone());
        let physical = crate::resolve_physical(&resolved);
        if let Some(reason) = open_ended_reason(&physical, ctx) {
            return Err(format!(
                "`{command}` would scan a target a search must not scan: {reason}. Use \
                 fs.search or fs.glob instead — they walk with the project's own ignore files, \
                 a deadline and a result cap, and they say what they did not look at"
            ));
        }
    }
    Ok(())
}

/// The search command this call amounts to, if it is one.
fn heavy_command(program: &str, args: &[String]) -> Option<String> {
    let program_stem = stem(program);
    if HEAVY_SEARCH_COMMANDS.contains(&program_stem.as_str()) {
        return Some(program_stem);
    }
    if !SHELLS.contains(&program_stem.as_str()) {
        return None;
    }
    let mut words = args.iter();
    let flag = words.next()?;
    if !SHELL_COMMAND_FLAGS.contains(&flag.as_str()) {
        return None;
    }
    let inner = stem(words.next()?);
    HEAVY_SEARCH_COMMANDS
        .contains(&inner.as_str())
        .then_some(inner)
}

/// The arguments that name a location, which is what the rejection table is asked about.
///
/// Flags are skipped, and so is the pattern: `grep -r needle src` searches `src`, and the word
/// `needle` is not a path. `find` and `tree` take their target first, `du` accepts several.
fn search_targets(command: &str, args: &[String]) -> Vec<String> {
    let mut paths: Vec<String> = Vec::new();
    let mut skip_next = false;
    for arg in args {
        if skip_next {
            skip_next = false;
            continue;
        }
        if arg.starts_with('-') || SHELL_COMMAND_FLAGS.contains(&arg.as_str()) {
            // `-e pattern`, `--include x`, `-t f`: the next word is not a target either.
            skip_next = matches!(
                arg.as_str(),
                "-e" | "--regexp" | "--include" | "-t" | "-name"
            );
            continue;
        }
        if HEAVY_SEARCH_COMMANDS.contains(&stem(arg).as_str()) {
            // The `cmd /c rg …` shape: the command word itself is not a target.
            continue;
        }
        paths.push(arg.trim_matches('"').to_string());
    }
    // `grep`/`rg`/`ag` take the pattern first; `find`/`fd`/`tree`/`du` take the target first.
    if !matches!(command, "find" | "fd" | "tree" | "du") && !paths.is_empty() {
        paths.remove(0);
    }
    if paths.is_empty() {
        // No target named: the command scans the directory it runs in.
        paths.push(".".to_string());
    }
    paths
}

/// A program's name without its extension, lowercased: `C:/bin/RG.EXE` is `rg`.
fn stem(program: &str) -> String {
    let last = program
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or(program)
        .to_ascii_lowercase();
    last.rsplit_once('.')
        .map(|(name, _)| name.to_string())
        .unwrap_or(last)
}
