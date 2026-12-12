//! A very small argument parser: the harness CLI needs flags, values and a
//! subcommand, and a dependency-free parser keeps the binary's dependency tree
//! equal to the crates it actually exercises.

pub struct Args {
    pub command: String,
    flags: Vec<String>,
    values: std::collections::BTreeMap<String, String>,
}

pub fn parse_args(argv: Vec<String>) -> Result<Args, String> {
    let mut command = String::new();
    let mut flags = Vec::new();
    let mut values = std::collections::BTreeMap::new();
    let mut iterator = argv.into_iter().peekable();
    while let Some(token) = iterator.next() {
        if !token.starts_with("--") && command.is_empty() {
            command = token;
            continue;
        }
        let token = token.trim_start_matches("--").to_string();
        if let Some((key, value)) = token.split_once('=') {
            values.insert(key.to_string(), value.to_string());
            continue;
        }
        match iterator.peek() {
            Some(next) if !next.starts_with("--") => {
                let value = iterator.next().unwrap_or_default();
                values.insert(token, value);
            }
            _ => flags.push(token),
        }
    }
    if command.is_empty() {
        command = "help".to_string();
    }
    Ok(Args {
        command,
        flags,
        values,
    })
}

impl Args {
    pub fn flag(&self, name: &str) -> bool {
        self.flags.iter().any(|flag| flag == name)
    }

    pub fn value(&self, name: &str) -> Option<String> {
        self.values.get(name).cloned()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(items: &[&str]) -> Args {
        parse_args(items.iter().map(|item| item.to_string()).collect()).expect("parse")
    }

    #[test]
    fn a_subcommand_and_flags_are_separated() {
        let args = parse(&["serve", "--root", "D:/x", "--stdio"]);
        assert_eq!(args.command, "serve");
        assert_eq!(args.value("root").as_deref(), Some("D:/x"));
        assert!(args.flag("stdio"));
    }

    #[test]
    fn equals_form_is_accepted() {
        let args = parse(&["run", "--task=task.json"]);
        assert_eq!(args.value("task").as_deref(), Some("task.json"));
    }

    #[test]
    fn no_arguments_means_help() {
        let args = parse(&[]);
        assert_eq!(args.command, "help");
    }
}
