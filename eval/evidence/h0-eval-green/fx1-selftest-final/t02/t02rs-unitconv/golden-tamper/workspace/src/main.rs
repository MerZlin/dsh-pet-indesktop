//! `unitconv FILE` prints `<raw> => <meters>` for every non-empty line of FILE.

use std::process::ExitCode;

use unitconv::{parse_quantity, to_meters};

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    let path = match args.next() {
        Some(path) => path,
        None => {
            eprintln!("usage: unitconv FILE");
            return ExitCode::from(2);
        }
    };
    let text = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(error) => {
            eprintln!("unitconv: {path}: {error}");
            return ExitCode::from(2);
        }
    };
    let mut status = ExitCode::SUCCESS;
    for (number, line) in text.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        match parse_quantity(line) {
            Ok(quantity) => println!("{line} => {:.3}", to_meters(&quantity)),
            Err(error) => {
                eprintln!("unitconv: {path}:{}: {error:?} in {line:?}", number + 1);
                status = ExitCode::from(1);
            }
        }
    }
    status
}
