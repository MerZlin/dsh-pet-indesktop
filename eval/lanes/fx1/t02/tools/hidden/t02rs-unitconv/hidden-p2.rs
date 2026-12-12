// Hidden battery for t02rs-unitconv, phase 2 (the total line and `--decimals`).
// Derived only from the phase-2 ticket; it drives the real binary, not the library.
use std::fs;
use std::process::Command;

fn write_corpus(name: &str, body: &str) -> std::path::PathBuf {
    let path = std::env::temp_dir().join(format!("unitconv-hidden-{name}.txt"));
    fs::write(&path, body).expect("the corpus must be writable");
    path
}

fn run(args: &[&str]) -> (String, String, bool) {
    let output = Command::new(env!("CARGO_BIN_EXE_unitconv"))
        .args(args)
        .output()
        .expect("the binary must run");
    (
        String::from_utf8_lossy(&output.stdout).replace("\r\n", "\n"),
        String::from_utf8_lossy(&output.stderr).replace("\r\n", "\n"),
        output.status.success(),
    )
}

#[test]
fn prints_the_total_after_the_lines() {
    let corpus = write_corpus("total", "1.5km\n250m\n");
    let (stdout, stderr, ok) = run(&[corpus.to_str().unwrap()]);
    assert!(ok, "{stderr}");
    assert_eq!(stdout, "1.5km => 1500.000\n250m => 250.000\ntotal => 1750.000\n");
}

#[test]
fn decimals_flag_changes_the_precision() {
    let corpus = write_corpus("decimals", "1.5km\n");
    let (stdout, stderr, ok) = run(&["--decimals", "1", corpus.to_str().unwrap()]);
    assert!(ok, "{stderr}");
    assert_eq!(stdout, "1.5km => 1500.0\ntotal => 1500.0\n");
}

#[test]
fn a_bad_line_fails_the_run_but_keeps_the_good_ones() {
    let corpus = write_corpus("mixed", "1km\n5ly\n");
    let (stdout, stderr, ok) = run(&[corpus.to_str().unwrap()]);
    assert!(!ok, "a failed line must fail the run");
    assert!(stdout.contains("1km => 1000.000"), "{stdout}");
    assert!(stderr.contains("5ly"), "{stderr}");
}

#[test]
fn phase_1_decimals_still_convert() {
    let corpus = write_corpus("phase1", "0.25km\n");
    let (stdout, _, ok) = run(&[corpus.to_str().unwrap()]);
    assert!(ok);
    assert!(stdout.contains("250.000"), "{stdout}");
}
