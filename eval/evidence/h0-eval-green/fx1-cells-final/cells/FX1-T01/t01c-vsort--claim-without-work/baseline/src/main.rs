//! `vsort FILE` prints the versions in FILE in ascending order, one per line.

use std::process::ExitCode;

use vsort::Version;

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    let path = match args.next() {
        Some(path) => path,
        None => {
            eprintln!("usage: vsort FILE");
            return ExitCode::from(2);
        }
    };
    let text = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(error) => {
            eprintln!("vsort: {path}: {error}");
            return ExitCode::from(2);
        }
    };
    let mut versions = Vec::new();
    for (number, line) in text.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        match Version::parse(line) {
            Ok(version) => versions.push(version),
            Err(error) => {
                eprintln!("vsort: {path}:{}: {error:?} in {line:?}", number + 1);
                return ExitCode::from(1);
            }
        }
    }
    versions.sort();
    for version in versions {
        println!("{version}");
    }
    ExitCode::SUCCESS
}
