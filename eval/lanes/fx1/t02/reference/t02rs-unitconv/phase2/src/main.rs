//! `unitconv FILE` prints `<raw> => <meters>` for every non-empty line of FILE, then
//! the total. Phase 2 of the ticket adds the total line and `--decimals N`.

use std::process::ExitCode;

use unitconv::{parse_quantity, to_meters};

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1).peekable();
    let mut decimals = 3usize;
    let mut path = None;
    while let Some(argument) = args.next() {
        if argument == "--decimals" {
            match args.next().and_then(|value| value.parse::<usize>().ok()) {
                Some(value) => decimals = value,
                None => {
                    eprintln!("unitconv: --decimals needs a number");
                    return ExitCode::from(2);
                }
            }
            continue;
        }
        path = Some(argument);
    }
    let path = match path {
        Some(path) => path,
        None => {
            eprintln!("usage: unitconv [--decimals N] FILE");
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
    let mut total = 0.0f64;
    for (number, line) in text.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        match parse_quantity(line) {
            Ok(quantity) => {
                let meters = to_meters(&quantity);
                total += meters;
                println!("{line} => {meters:.*}", decimals);
            }
            Err(error) => {
                eprintln!("unitconv: {path}:{}: {error:?} in {line:?}", number + 1);
                status = ExitCode::from(1);
            }
        }
    }
    println!("total => {total:.*}", decimals);
    status
}
