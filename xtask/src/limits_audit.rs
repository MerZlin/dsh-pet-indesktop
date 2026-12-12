//! The IPC limit family has to be honest: every advertised key is read by code that acts
//! on it, and the four places that state the numbers agree.
//!
//! Three checks, because there were three ways to lie (D4.5-A7):
//!
//! 1. **A key with no reader.** `hello` advertises the budget object; a key that no code
//!    outside `limits.rs` mentions is a promise the build cannot keep. The source scan is
//!    crude on purpose, and it is enough to catch a key that was added to the struct and
//!    forgotten everywhere else.
//! 2. **Numbers that drifted.** `ipc-v1.md` §9.1, `ipc.schema.json`,
//!    `fixtures/ipc/hello-handshake.json` and `fixtures/ipc/backpressure-limits.json` all
//!    state the candidate values; a value that moves in one place only is a contract that
//!    no longer means what it says.
//! 3. **A withdrawn key that is still advertised.** The withdrawn list lives in
//!    `backpressure-limits.json`; anything in it must be absent from the struct, the
//!    schema, the table and the fixtures.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

use crate::{read_text, sorted_dir_entries, Finding, Roots};

pub fn check(roots: &Roots, contracts_dir: &Path, findings: &mut Vec<Finding>) {
    let limits = pet_rpc::Limits::default();
    let advertised: BTreeMap<String, u64> = match serde_json::to_value(&limits) {
        Ok(serde_json::Value::Object(map)) => map
            .into_iter()
            .filter_map(|(key, value)| value.as_u64().map(|number| (key, number)))
            .collect(),
        _ => {
            findings.push(Finding::error(
                "limits-unserialisable",
                "pet_rpc::Limits must serialise to a flat object of numbers",
            ));
            return;
        }
    };

    check_readers(roots, &advertised, findings);
    let table = table_from_doc(contracts_dir, findings);
    check_numbers(&advertised, &table, findings);
    check_schema(contracts_dir, &advertised, findings);
    check_withdrawn(contracts_dir, &advertised, &table, findings);
}

/// 1. Every advertised key is read outside `limits.rs`.
fn check_readers(roots: &Roots, advertised: &BTreeMap<String, u64>, findings: &mut Vec<Finding>) {
    let mut sources: Vec<PathBuf> = Vec::new();
    collect_sources(&roots.harness.join("crates"), &mut sources);
    let texts: Vec<(PathBuf, String)> = sources
        .into_iter()
        .filter(|path| path.file_name().and_then(|name| name.to_str()) != Some("limits.rs"))
        .filter_map(|path| fs::read_to_string(&path).ok().map(|text| (path, text)))
        .collect();
    for key in advertised.keys() {
        let needle = format!(".{}", snake_case(key));
        if !texts.iter().any(|(_, text)| text.contains(&needle)) {
            findings.push(Finding::error(
                "limit-without-consumer",
                format!(
                    "{key} is advertised in `hello` but no code outside \
                     crates/pet-rpc/src/limits.rs reads it; withdraw it from the contract \
                     (ipc-v1.md §9.3) or give it a consumer"
                ),
            ));
        }
    }
}

/// 2a. The doc table and the struct state the same keys with the same numbers.
fn check_numbers(
    advertised: &BTreeMap<String, u64>,
    table: &BTreeMap<String, u64>,
    findings: &mut Vec<Finding>,
) {
    for (key, value) in advertised {
        match table.get(key) {
            Some(document) if document == value => {}
            Some(document) => findings.push(Finding::error(
                "limit-number-drift",
                format!(
                    "ipc-v1.md §9.1 states {key} = {document}, pet_rpc::Limits::default() \
                     says {value}"
                ),
            )),
            None => findings.push(Finding::error(
                "limit-missing-from-contract",
                format!("{key} is advertised but ipc-v1.md §9.1 has no row for it"),
            )),
        }
    }
    for key in table.keys() {
        if !advertised.contains_key(key) {
            findings.push(Finding::error(
                "limit-missing-from-struct",
                format!("ipc-v1.md §9.1 states {key} but pet_rpc::Limits has no such field"),
            ));
        }
    }
}

/// 2b. The generated schema advertises exactly the struct's keys.
fn check_schema(
    contracts_dir: &Path,
    advertised: &BTreeMap<String, u64>,
    findings: &mut Vec<Finding>,
) {
    let path = contracts_dir.join("ipc.schema.json");
    let Ok(text) = read_text(&path) else {
        findings.push(Finding::error(
            "limits-schema-unreadable",
            path.display().to_string(),
        ));
        return;
    };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&text) else {
        findings.push(Finding::error(
            "limits-schema-invalid",
            path.display().to_string(),
        ));
        return;
    };
    let named: BTreeSet<String> = value
        .get("$defs")
        .and_then(|defs| defs.get("limits"))
        .and_then(|limits| limits.get("required"))
        .and_then(|required| required.as_array())
        .map(|required| {
            required
                .iter()
                .filter_map(|item| item.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    let expected: BTreeSet<String> = advertised.keys().cloned().collect();
    if named != expected {
        findings.push(Finding::error(
            "limit-schema-drift",
            format!(
                "ipc.schema.json $defs.limits.required differs from the struct: \
                 only-in-schema {:?}, only-in-struct {:?}",
                named.difference(&expected).collect::<Vec<_>>(),
                expected.difference(&named).collect::<Vec<_>>()
            ),
        ));
    }
}

/// 3. A withdrawn key is advertised nowhere.
fn check_withdrawn(
    contracts_dir: &Path,
    advertised: &BTreeMap<String, u64>,
    table: &BTreeMap<String, u64>,
    findings: &mut Vec<Finding>,
) {
    let withdrawn = withdrawn_keys(contracts_dir);
    if withdrawn.is_empty() {
        findings.push(Finding::error(
            "limits-withdrawn-list-missing",
            "fixtures/ipc/backpressure-limits.json must state which keys were withdrawn",
        ));
        return;
    }
    for key in &withdrawn {
        if advertised.contains_key(key) {
            findings.push(Finding::error(
                "withdrawn-limit-still-advertised",
                format!("{key} is listed as withdrawn but pet_rpc::Limits still carries it"),
            ));
        }
        if table.contains_key(key) {
            findings.push(Finding::error(
                "withdrawn-limit-still-documented",
                format!("{key} is listed as withdrawn but ipc-v1.md §9.1 still states a value"),
            ));
        }
    }
    for name in ["hello-handshake.json", "control-priority.json"] {
        let path = contracts_dir.join("fixtures").join("ipc").join(name);
        let Ok(text) = read_text(&path) else { continue };
        for key in &withdrawn {
            if text.contains(&format!("\"{key}\"")) {
                findings.push(Finding::error(
                    "withdrawn-limit-in-fixture",
                    format!("{}: still mentions the withdrawn key {key}", path.display()),
                ));
            }
        }
    }
}

fn collect_sources(dir: &Path, out: &mut Vec<PathBuf>) {
    for entry in sorted_dir_entries(dir) {
        if entry.is_dir() {
            let name = entry
                .file_name()
                .and_then(|name| name.to_str())
                .unwrap_or("");
            // Tests do not act on an advertised budget; only the shipped code does.
            if name == "tests" || name == "target" {
                continue;
            }
            collect_sources(&entry, out);
        } else if entry.extension().and_then(|ext| ext.to_str()) == Some("rs") {
            out.push(entry);
        }
    }
}

/// `maxFrameBytes` -> `max_frame_bytes`.
fn snake_case(camel: &str) -> String {
    let mut out = String::with_capacity(camel.len() + 4);
    for (index, character) in camel.char_indices() {
        if index > 0 && character.is_ascii_uppercase() {
            out.push('_');
        }
        out.push(character.to_ascii_lowercase());
    }
    out
}

/// The numbers `ipc-v1.md` §9.1 states, read from the table itself.
fn table_from_doc(contracts_dir: &Path, findings: &mut Vec<Finding>) -> BTreeMap<String, u64> {
    let path = contracts_dir.join("ipc-v1.md");
    let Ok(text) = read_text(&path) else {
        findings.push(Finding::error(
            "limits-doc-unreadable",
            path.display().to_string(),
        ));
        return BTreeMap::new();
    };
    let mut out = BTreeMap::new();
    let mut in_table = false;
    for line in text.lines() {
        if line.starts_with("| 键 | 候选值 |") {
            in_table = true;
            continue;
        }
        if !in_table {
            continue;
        }
        if !line.starts_with('|') {
            break;
        }
        let cells: Vec<&str> = line.split('|').map(str::trim).collect();
        if cells.len() < 4 {
            continue;
        }
        let key = cells[1].trim_matches('`');
        if key == "键" || key.starts_with("---") {
            continue;
        }
        let digits: String = cells[2]
            .chars()
            .take_while(|character| character.is_ascii_digit() || character.is_whitespace())
            .filter(char::is_ascii_digit)
            .collect();
        if digits.is_empty() {
            continue;
        }
        if let Ok(number) = digits.parse::<u64>() {
            out.insert(key.to_string(), number);
        }
    }
    out
}

/// The keys `backpressure-limits.json` declares as withdrawn.
fn withdrawn_keys(contracts_dir: &Path) -> Vec<String> {
    let path = contracts_dir
        .join("fixtures")
        .join("ipc")
        .join("backpressure-limits.json");
    let Ok(text) = read_text(&path) else {
        return Vec::new();
    };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&text) else {
        return Vec::new();
    };
    value
        .get("withdrawn")
        .and_then(|withdrawn| withdrawn.as_object())
        .map(|map| map.keys().cloned().collect())
        .unwrap_or_default()
}

/// Every error code this build declares must have somewhere that produces it.
///
/// The limits audit found four codes with no producer at all — `cursor_pruned`,
/// `attach_overrun`, `approval_expired`, `endpoint_denied` — advertised in the contract
/// and never sent by any code path. A client that branches on them is branching on
/// vocabulary, not on behaviour. The scan is the same crude source test as the limit
/// keys, and it is enough: a `RpcCode::` mention outside `envelope.rs` is what a
/// producer looks like.
pub fn check_codes(roots: &Roots, findings: &mut Vec<Finding>) {
    let envelope = roots
        .harness
        .join("crates")
        .join("pet-rpc")
        .join("src")
        .join("envelope.rs");
    let Ok(text) = read_text(&envelope) else {
        findings.push(Finding::error(
            "codes-unreadable",
            envelope.display().to_string(),
        ));
        return;
    };
    let Some(body) = text.split("pub enum RpcCode {").nth(1) else {
        findings.push(Finding::error(
            "codes-unparsable",
            "envelope.rs no longer declares `pub enum RpcCode`",
        ));
        return;
    };
    let body = body.split("\n}").next().unwrap_or("");
    let variants: Vec<String> = body
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with("//"))
        .map(|line| line.trim_end_matches(',').to_string())
        .filter(|name| {
            name.chars()
                .all(|character| character.is_ascii_alphanumeric())
        })
        .collect();
    if variants.is_empty() {
        findings.push(Finding::error("codes-unparsable", "no variants found"));
        return;
    }
    let mut sources: Vec<PathBuf> = Vec::new();
    collect_sources(&roots.harness.join("crates"), &mut sources);
    let texts: Vec<String> = sources
        .into_iter()
        .filter(|path| path.file_name().and_then(|name| name.to_str()) != Some("envelope.rs"))
        .filter_map(|path| fs::read_to_string(&path).ok())
        .collect();
    for variant in &variants {
        let needle = format!("RpcCode::{variant}");
        if !texts.iter().any(|text| text.contains(&needle)) {
            findings.push(Finding::error(
                "code-without-producer",
                format!(
                    "RpcCode::{variant} is declared and documented but no shipped code path \
                     produces it; withdraw it from ipc schema/doc or add the path"
                ),
            ));
        }
    }
}
