//! Contract generation and the G1 contract gates.
//!
//! `generate` writes every generated artifact from the pet-types declarations;
//! `check` re-derives them and reports every drift, inventory gap and boundary
//! violation it can prove from the tree. Nothing is cached between runs: both
//! commands rebuild the expected bytes and compare them with what is on disk,
//! so a hand edit of a generated file is a hard error.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

use pet_types::digest::sha256_hex;

/// Where the harness workspace and (optionally) the petcore worktree live.
#[derive(Clone, Debug)]
pub struct Roots {
    pub harness: PathBuf,
    pub petcore: Option<PathBuf>,
}

fn is_workspace_root(path: &Path) -> bool {
    path.join("Cargo.toml").is_file()
        && path.join("xtask").is_dir()
        && path.join("crates").join("pet-types").is_dir()
}

impl Roots {
    /// Resolves roots at runtime so a moved workspace never reads the tree it
    /// was compiled in. The current workspace directory wins; binaries launched
    /// elsewhere fall back to their own `target/debug|release` ancestry.
    pub fn resolve(root: Option<PathBuf>, petcore: Option<PathBuf>) -> Roots {
        let harness = root.unwrap_or_else(|| {
            if let Ok(cwd) = std::env::current_dir() {
                if is_workspace_root(&cwd) {
                    return cwd;
                }
            }
            if let Ok(exe) = std::env::current_exe() {
                if let Some(root) = exe.ancestors().find(|path| is_workspace_root(path)) {
                    return root.to_path_buf();
                }
            }
            panic!("cannot locate harness workspace; pass --root explicitly")
        });
        let petcore = petcore.or_else(|| {
            harness
                .parent()
                .map(|parent| parent.join("petcore-5.0"))
                .filter(|candidate| candidate.join("petcore").is_dir())
        });
        Roots { harness, petcore }
    }

    pub fn contracts_dir(&self) -> PathBuf {
        self.harness.join("contracts")
    }

    pub fn harness_client_dir(&self) -> Option<PathBuf> {
        self.petcore
            .as_ref()
            .map(|root| root.join("petcore").join("harness_client"))
    }

    pub fn baseline_file(&self) -> PathBuf {
        self.harness
            .join("crates")
            .join("pet-types")
            .join("baseline")
            .join("contracts-semantic-baseline.json")
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Level {
    Error,
    Note,
    Skip,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Finding {
    pub level: Level,
    pub code: &'static str,
    pub message: String,
}

impl Finding {
    fn error(code: &'static str, message: impl Into<String>) -> Self {
        Finding {
            level: Level::Error,
            code,
            message: message.into(),
        }
    }

    fn note(code: &'static str, message: impl Into<String>) -> Self {
        Finding {
            level: Level::Note,
            code,
            message: message.into(),
        }
    }

    fn skip(code: &'static str, message: impl Into<String>) -> Self {
        Finding {
            level: Level::Skip,
            code,
            message: message.into(),
        }
    }

    pub fn is_error(&self) -> bool {
        self.level == Level::Error
    }

    pub fn has_errors(findings: &[Finding]) -> bool {
        findings.iter().any(Finding::is_error)
    }
}

/// A set of files the generator would write.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Plan {
    pub files: Vec<(PathBuf, String)>,
}

impl Plan {
    pub fn get(&self, path: &Path) -> Option<&str> {
        self.files
            .iter()
            .find(|(candidate, _)| candidate == path)
            .map(|(_, text)| text.as_str())
    }
}

fn read_text(path: &Path) -> Result<String, String> {
    fs::read_to_string(path).map_err(|error| format!("{}: {error}", path.display()))
}

/// The generator's single line-ending convention: LF on every platform.
/// Windows checkouts (`core.autocrlf`) can hand back CRLF copies of tracked
/// files; writing and comparing through this function keeps a checkout from
/// masquerading as artifact drift while real byte edits stay red.
pub(crate) fn canonical_text(text: &str) -> String {
    if !text.contains('\r') {
        return text.to_string();
    }
    text.replace("\r\n", "\n").replace('\r', "\n")
}

fn sorted_dir_entries(dir: &Path) -> Vec<PathBuf> {
    let mut entries: Vec<PathBuf> = match fs::read_dir(dir) {
        Ok(entries) => entries
            .filter_map(|entry| entry.ok())
            .map(|entry| entry.path())
            .collect(),
        Err(_) => Vec::new(),
    };
    entries.sort();
    entries
}

/// `(category, sorted fixture file names)` for every category on disk.
pub fn fixture_inventory(contracts_dir: &Path) -> BTreeMap<String, Vec<String>> {
    let mut out = BTreeMap::new();
    let fixtures = contracts_dir.join("fixtures");
    for entry in sorted_dir_entries(&fixtures) {
        if !entry.is_dir() {
            continue;
        }
        let category = entry
            .file_name()
            .map(|name| name.to_string_lossy().to_string())
            .unwrap_or_default();
        let mut files = Vec::new();
        for file in sorted_dir_entries(&entry) {
            if file.is_file() {
                if let Some(name) = file.file_name() {
                    files.push(name.to_string_lossy().to_string());
                }
            }
        }
        out.insert(category, files);
    }
    out
}

/// Sorted names of the markdown documents in `contracts/`.
pub fn docs_inventory(contracts_dir: &Path) -> Vec<String> {
    let mut out = Vec::new();
    for entry in sorted_dir_entries(contracts_dir) {
        if entry.is_file()
            && !entry.ends_with(snapshots::SYSTEM_PROMPT)
            && entry.extension().and_then(|ext| ext.to_str()) == Some("md")
        {
            if let Some(name) = entry.file_name() {
                out.push(name.to_string_lossy().to_string());
            }
        }
    }
    out
}

/// Builds every artifact the generator owns, in memory.
pub fn plan(roots: &Roots) -> Result<Plan, String> {
    let contracts_dir = roots.contracts_dir();
    let fixtures = fixture_inventory(&contracts_dir);
    let docs = docs_inventory(&contracts_dir);

    let mut artifacts = Vec::new();
    let mut files: Vec<(PathBuf, String)> = Vec::new();

    for contract in pet_types::all_contracts() {
        let node = (contract.build)();
        let text = pet_types::emit(&node);
        let canonical = pet_types::canonicalize(&node);
        artifacts.push(pet_types::manifest::ContractArtifact {
            id: contract.id,
            schema_file: contract.schema_file,
            title: node.title.clone().unwrap_or_default(),
            schema_sha256: sha256_hex(text.as_bytes()),
            canonical_sha256: sha256_hex(canonical.as_bytes()),
            fixture_categories: contract.fixture_categories.to_vec(),
            docs: contract.docs.to_vec(),
            source_file: contract.source_file,
        });
        files.push((contracts_dir.join(contract.schema_file), text));
    }

    let fixture_list: Vec<(String, Vec<String>)> = fixtures
        .iter()
        .map(|(category, list)| (category.clone(), list.clone()))
        .collect();
    let manifest = pet_types::manifest::render(&artifacts, &fixture_list, &docs);
    files.push((
        contracts_dir.join(pet_types::manifest::MANIFEST_FILE),
        manifest,
    ));

    if let Some(client_dir) = roots.harness_client_dir() {
        let types = pet_types::types_module();
        files.push((client_dir.join("types.py"), types.clone()));
        files.push((
            client_dir.join("_generated_manifest.json"),
            pet_types::petcore_manifest(&types),
        ));
        files.push((client_dir.join("__init__.py"), pet_types::init_module()));
    }

    Ok(Plan { files })
}

/// Writes a plan, creating parent directories as needed.
pub fn write_plan(plan: &Plan) -> Result<usize, String> {
    for (path, text) in &plan.files {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).map_err(|error| format!("{}: {error}", parent.display()))?;
        }
        fs::write(path, canonical_text(text))
            .map_err(|error| format!("{}: {error}", path.display()))?;
    }
    Ok(plan.files.len())
}

fn dependency_edges(roots: &Roots) -> Result<Vec<(String, String, String)>, String> {
    let mut members: Vec<(String, PathBuf)> = Vec::new();
    let mut crates_dir_members = sorted_dir_entries(&roots.harness.join("crates"));
    crates_dir_members.push(roots.harness.join("xtask"));
    for member_dir in crates_dir_members {
        let manifest = member_dir.join("Cargo.toml");
        if !manifest.is_file() {
            continue;
        }
        let text = read_text(&manifest)?;
        let parsed: toml::Value = text
            .parse()
            .map_err(|error| format!("{}: {error}", manifest.display()))?;
        let name = parsed
            .get("package")
            .and_then(|package| package.get("name"))
            .and_then(|name| name.as_str())
            .ok_or_else(|| format!("{}: missing package.name", manifest.display()))?
            .to_string();
        members.push((name, member_dir));
    }

    let member_names: BTreeSet<String> = members.iter().map(|(name, _)| name.clone()).collect();
    let mut edges = Vec::new();
    for (name, dir) in &members {
        let text = read_text(&dir.join("Cargo.toml"))?;
        let parsed: toml::Value = text
            .parse()
            .map_err(|error| format!("{}: {error}", dir.join("Cargo.toml").display()))?;
        for section in ["dependencies", "dev-dependencies", "build-dependencies"] {
            let Some(table) = parsed.get(section).and_then(|value| value.as_table()) else {
                continue;
            };
            for (dep_name, spec) in table {
                let aliased_package = spec
                    .get("package")
                    .and_then(|package| package.as_str())
                    .unwrap_or(dep_name);
                if member_names.contains(aliased_package) {
                    edges.push((
                        name.clone(),
                        aliased_package.to_string(),
                        section.to_string(),
                    ));
                } else if spec.get("path").is_some() && !member_names.contains(aliased_package) {
                    return Err(format!(
                        "{name} depends on path crate {aliased_package:?} which is not a workspace member"
                    ));
                }
            }
        }
    }
    Ok(edges)
}

/// Dependency edges that architecture rule 2 forbids outright.
pub const FORBIDDEN_EDGES: &[(&str, &str)] = &[
    ("pet-kernel", "pet-providers"),
    ("pet-kernel", "pet-tools"),
    ("pet-kernel", "pet-rpc"),
];

/// Workspace-crate dependency edges that are registered and allowed.
///
/// Registering an edge is a deliberate act: the gate exists so a crate cannot
/// acquire an adapter dependency by accident. The R1 harness edges below follow
/// the same rule the forbidden list encodes — the kernel owns the ports, adapters
/// point at the kernel, and only the binary may know every crate.
pub const ALLOWED_EDGES: &[(&str, &str)] = &[
    ("xtask", "pet-types"),
    // The limit audit compares the advertised budgets against the code that reads them,
    // and `pet_rpc::Limits::default()` is the advertisement itself (D4.5-A7). xtask is the
    // gate, not a shipped crate, so this edge does not make the protocol engine a
    // dependency of anything the user runs.
    ("xtask", "pet-rpc"),
    ("xtask", "pet-harness"),
    ("xtask", "pet-kernel"),
    ("xtask", "pet-loop"),
    ("xtask", "pet-providers"),
    ("xtask", "pet-store"),
    // Adapters depend on the kernel's ports, never on each other.
    ("pet-store", "pet-kernel"),
    ("pet-permission", "pet-kernel"),
    ("pet-context", "pet-kernel"),
    ("pet-tools", "pet-kernel"),
    ("pet-providers", "pet-kernel"),
    // The loop drives persisted turns and the permission engine; it never holds a
    // provider, a tool registry or a transport handle.
    ("pet-loop", "pet-kernel"),
    ("pet-loop", "pet-store"),
    ("pet-loop", "pet-permission"),
    ("pet-loop", "pet-context"),
    // The loop applies plan revisions: `plan` is a tool, so the loop that dispatches tools
    // reads the plan document the tool writes (`runner/tool_call.rs` parses the revision a
    // plan tool call produced). It is still one direction only — `pet-tools` knows nothing
    // about the loop.
    ("pet-loop", "pet-tools"),
    // The protocol engine speaks the loop's display/approval vocabulary.
    ("pet-rpc", "pet-kernel"),
    ("pet-rpc", "pet-loop"),
    // Only the binary knows all of them.
    // `pet-context` is a **dev**-dependency: the binary does not assemble context (the loop
    // owns that), but the tests that assert what a request on a forked branch carries have to
    // do it with the same assembler the loop uses — a second, hand-rolled history in a test
    // would prove nothing (R1a message recall).
    ("pet-harness", "pet-context"),
    ("pet-harness", "pet-kernel"),
    ("pet-harness", "pet-store"),
    ("pet-harness", "pet-permission"),
    ("pet-harness", "pet-tools"),
    ("pet-harness", "pet-providers"),
    ("pet-harness", "pet-loop"),
    ("pet-harness", "pet-rpc"),
];

fn check_dependencies(roots: &Roots, findings: &mut Vec<Finding>) {
    let edges = match dependency_edges(roots) {
        Ok(edges) => edges,
        Err(message) => {
            findings.push(Finding::error("dependency-unreadable", message));
            return;
        }
    };
    for (from, to, section) in &edges {
        if FORBIDDEN_EDGES.iter().any(|(a, b)| a == from && b == to) {
            findings.push(Finding::error(
                "dependency-forbidden",
                format!("{from} must not depend on {to} (architecture rule 2)"),
            ));
            continue;
        }
        if !ALLOWED_EDGES.iter().any(|(a, b)| a == from && b == to) {
            findings.push(Finding::error(
                "dependency-unregistered",
                format!("{from} -> {to} ({section}) is not in ALLOWED_EDGES"),
            ));
        }
    }
}

fn parse_json_file(path: &Path, findings: &mut Vec<Finding>, code: &'static str) {
    let text = match read_text(path) {
        Ok(text) => text,
        Err(message) => {
            findings.push(Finding::error(code, message));
            return;
        }
    };
    if let Err(error) = serde_json::from_str::<serde_json::Value>(&text) {
        findings.push(Finding::error(
            code,
            format!("{}: invalid JSON: {error}", path.display()),
        ));
    }
}

fn canonical_digest_of_file(path: &Path) -> Result<String, String> {
    let text = read_text(path)?;
    let value: serde_json::Value = serde_json::from_str(&text)
        .map_err(|error| format!("{}: invalid JSON: {error}", path.display()))?;
    let canonical =
        serde_json::to_string(&value).map_err(|error| format!("{}: {error}", path.display()))?;
    Ok(sha256_hex(canonical.as_bytes()))
}

fn check_baseline(roots: &Roots, findings: &mut Vec<Finding>) {
    let path = roots.baseline_file();
    let text = match read_text(&path) {
        Ok(text) => text,
        Err(message) => {
            findings.push(Finding::error("baseline-missing", message));
            return;
        }
    };
    let baseline: serde_json::Value = match serde_json::from_str(&text) {
        Ok(value) => value,
        Err(error) => {
            findings.push(Finding::error(
                "baseline-invalid",
                format!("{}: {error}", path.display()),
            ));
            return;
        }
    };
    let frozen = match baseline
        .get("contracts")
        .and_then(|value| value.as_object())
    {
        Some(map) => map.clone(),
        None => {
            findings.push(Finding::error(
                "baseline-invalid",
                format!("{}: no contracts object", path.display()),
            ));
            return;
        }
    };

    // Revision records, oldest first. The chain check below reads the last one per contract;
    // `Vec<Value>` because the loop only needs two keys out of each record.
    let revisions: Vec<serde_json::Value> = baseline
        .get("revisions")
        .and_then(serde_json::Value::as_array)
        .cloned()
        .unwrap_or_default();

    for contract in pet_types::all_contracts() {
        let expected = frozen
            .get(contract.id)
            .and_then(|entry| entry.get("canonicalSha256"))
            .and_then(|value| value.as_str());
        let Some(expected) = expected else {
            findings.push(Finding::error(
                "baseline-incomplete",
                format!("{}: no frozen digest for {}", path.display(), contract.id),
            ));
            continue;
        };
        let emitted = pet_types::canonicalize(&(contract.build)());
        let emitted_digest = sha256_hex(emitted.as_bytes());
        if emitted_digest != expected {
            findings.push(Finding::error(
                "baseline-semantics-changed",
                format!(
                    "{}: declaration digest {emitted_digest} != frozen {expected} (semantic change \
                     requires approval; see contracts-semantic-baseline.json)",
                    contract.id
                ),
            ));
        }
        let on_disk = roots.contracts_dir().join(contract.schema_file);
        match canonical_digest_of_file(&on_disk) {
            Ok(digest) if digest != expected => findings.push(Finding::error(
                "baseline-file-semantics-changed",
                format!(
                    "{}: on-disk digest {digest} != frozen {expected}",
                    on_disk.display()
                ),
            )),
            Ok(_) => {}
            Err(message) => findings.push(Finding::error("contracts-missing", message)),
        }
    }

    // The chain: a contract that keeps revision records must have its frozen digest equal the
    // **last** record's `newSha256`.
    //
    // Without this, a digest can be edited in the frozen table alone and every other check
    // still passes — the declaration matches the frozen value and the on-disk file matches it
    // too, because both were regenerated from the same declaration. That is exactly how
    // `ipc` and `turn-lifecycle` each acquired an unrecorded jump, and no gate noticed on the
    // day it happened. Contracts with no records at all are skipped: the three of them
    // predate the revision table, and inventing history for them would be worse than saying
    // nothing.
    for (id, entry) in &frozen {
        let Some(frozen_digest) = entry
            .get("canonicalSha256")
            .and_then(|value| value.as_str())
        else {
            continue;
        };
        let last_recorded = revisions
            .iter()
            .rfind(|record| record.get("contract").and_then(|value| value.as_str()) == Some(id))
            .and_then(|record| record.get("newSha256"))
            .and_then(|value| value.as_str());
        let Some(last_recorded) = last_recorded else {
            continue;
        };
        if last_recorded != frozen_digest {
            findings.push(Finding::error(
                "baseline-chain-broken",
                format!(
                    "{id}: frozen digest {frozen_digest} is not the last revision's newSha256 \
                     ({last_recorded}); a digest moved without a record (see the revisions \
                     array in {})",
                    path.display()
                ),
            ));
        }
    }
}

fn check_forbidden_sources(roots: &Roots, findings: &mut Vec<Finding>) {
    let contracts_src = roots
        .harness
        .join("crates")
        .join("pet-types")
        .join("src")
        .join("contracts");
    for entry in sorted_dir_entries(&contracts_src) {
        if entry.extension().and_then(|ext| ext.to_str()) != Some("rs") {
            continue;
        }
        let text = match read_text(&entry) {
            Ok(text) => text,
            Err(message) => {
                findings.push(Finding::error("declaration-unreadable", message));
                continue;
            }
        };
        for needle in ["include_str!", "include_bytes!", "serde_json::from_str"] {
            if text.contains(needle) {
                findings.push(Finding::error(
                    "declaration-embeds-json",
                    format!(
                        "{}: contains {needle:?}; declarations must build the IR, not embed JSON text",
                        entry.display()
                    ),
                ));
            }
        }
    }
}

pub mod eval;
mod limits_audit;
pub mod snapshots;

/// Every gate the CI job runs. Returns all findings, not just the first.
pub fn check(roots: &Roots) -> Vec<Finding> {
    let mut findings: Vec<Finding> = Vec::new();
    let contracts_dir = roots.contracts_dir();

    // 1. Determinism: the same tree must produce the same bytes twice.
    let first = match plan(roots) {
        Ok(plan) => plan,
        Err(message) => {
            findings.push(Finding::error("generate-failed", message));
            return findings;
        }
    };
    match plan(roots) {
        Ok(second) if second != first => findings.push(Finding::error(
            "generate-nondeterministic",
            "two consecutive plans differ",
        )),
        Ok(_) => {}
        Err(message) => findings.push(Finding::error("generate-failed", message)),
    }

    // 2. Freshness of every generated artifact (hand edit or stale generation).
    for (path, expected) in &first.files {
        match fs::read_to_string(path) {
            Ok(actual) if canonical_text(&actual) == canonical_text(expected) => {}
            Ok(actual) => findings.push(Finding::error(
                "artifact-stale",
                format!(
                    "{}: generated file differs from its declaration ({} vs {} bytes); \
                     run `cargo run -p xtask -- generate`",
                    path.display(),
                    actual.len(),
                    expected.len()
                ),
            )),
            Err(_) => findings.push(Finding::error(
                "artifact-missing",
                format!(
                    "{}: generated file is missing; run `cargo run -p xtask -- generate`",
                    path.display()
                ),
            )),
        }
    }

    // 3. The IPC limit family: every advertised key has a reader, the numbers agree
    //    in the four places that state them, and a withdrawn key is advertised nowhere.
    limits_audit::check(roots, &contracts_dir, &mut findings);
    limits_audit::check_codes(roots, &mut findings);

    // 4. Every contract document and fixture on disk parses.
    for entry in sorted_dir_entries(&contracts_dir) {
        if entry.extension().and_then(|ext| ext.to_str()) == Some("json") {
            parse_json_file(&entry, &mut findings, "contract-parse");
        }
    }
    let fixtures = fixture_inventory(&contracts_dir);
    for (category, files) in &fixtures {
        for file in files {
            let path = contracts_dir.join("fixtures").join(category).join(file);
            if path.extension().and_then(|ext| ext.to_str()) == Some("json") {
                parse_json_file(&path, &mut findings, "fixture-parse");
            }
        }
    }

    // 4. Contract inventory, in both directions.
    let registered: BTreeSet<String> = pet_types::all_contracts()
        .iter()
        .map(|contract| contract.schema_file.to_string())
        .collect();
    for entry in sorted_dir_entries(&contracts_dir) {
        let Some(name) = entry
            .file_name()
            .map(|name| name.to_string_lossy().to_string())
        else {
            continue;
        };
        if name.ends_with(".schema.json") && !registered.contains(&name) {
            findings.push(Finding::error(
                "contract-unregistered",
                format!("contracts/{name}: not declared in the pet-types registry"),
            ));
        }
    }
    for schema_file in &registered {
        if !contracts_dir.join(schema_file).is_file() {
            findings.push(Finding::error(
                "contract-missing",
                format!("contracts/{schema_file}: declared but not generated"),
            ));
        }
    }
    let registered_categories: BTreeSet<&str> = pet_types::registry::fixture_categories()
        .into_iter()
        .collect();
    for category in &registered_categories {
        if !fixtures.contains_key(*category) {
            findings.push(Finding::error(
                "fixture-category-missing",
                format!("contracts/fixtures/{category}: declared but absent"),
            ));
        }
        if fixtures
            .get(*category)
            .is_some_and(|files| files.is_empty())
        {
            findings.push(Finding::error(
                "fixture-category-empty",
                format!("contracts/fixtures/{category}: no fixture files"),
            ));
        }
    }
    for category in fixtures.keys() {
        if !registered_categories.contains(category.as_str()) {
            findings.push(Finding::error(
                "fixture-category-unregistered",
                format!("contracts/fixtures/{category}: not referenced by any contract"),
            ));
        }
    }
    let docs = docs_inventory(&contracts_dir);
    let documented = pet_types::registry::documented_files();
    for doc in &documented {
        if !docs.iter().any(|present| present == doc) {
            findings.push(Finding::error(
                "doc-missing",
                format!("contracts/{doc}: referenced by the registry but absent"),
            ));
        }
    }
    for doc in &docs {
        if !documented.iter().any(|referenced| referenced == doc) {
            findings.push(Finding::error(
                "doc-unregistered",
                format!("contracts/{doc}: not referenced by any contract"),
            ));
        }
    }

    // 5. Architecture boundaries.
    check_dependencies(roots, &mut findings);
    check_forbidden_sources(roots, &mut findings);

    // 6. Frozen contract semantics.
    check_baseline(roots, &mut findings);
    snapshots::check(roots, &mut findings);

    // 7. Python-side generated artifacts (only when the worktree is present).
    match roots.harness_client_dir() {
        Some(dir) if dir.is_dir() => {
            for name in ["types.py", "_generated_manifest.json", "__init__.py"] {
                let path = dir.join(name);
                let planned = first.files.iter().any(|(candidate, _)| candidate == &path);
                if !planned {
                    findings.push(Finding::error(
                        "petcore-artifact-unplanned",
                        format!("{}: not produced by the generator", path.display()),
                    ));
                }
            }
        }
        Some(dir) => findings.push(Finding::skip(
            "petcore-worktree-absent",
            format!(
                "{}: petcore harness_client not present; Python stub gates skipped",
                dir.display()
            ),
        )),
        None => findings.push(Finding::skip(
            "petcore-worktree-absent",
            "petcore worktree not found; Python stub gates skipped",
        )),
    }

    findings.push(Finding::note(
        "summary",
        format!(
            "{} contracts, {} fixture files in {} categories, {} generated files",
            registered.len(),
            fixtures.values().map(Vec::len).sum::<usize>(),
            fixtures.len(),
            first.files.len()
        ),
    ));

    findings
}

/// Runs `check` and returns the process exit code, printing findings.
pub fn report(findings: &[Finding]) -> i32 {
    for finding in findings {
        let label = match finding.level {
            Level::Error => "ERROR",
            Level::Note => "NOTE",
            Level::Skip => "SKIP",
        };
        println!("{label} {:>24}: {}", finding.code, finding.message);
    }
    if Finding::has_errors(findings) {
        println!(
            "FAIL: {} error(s)",
            findings.iter().filter(|finding| finding.is_error()).count()
        );
        1
    } else {
        println!("PASS: no drift found");
        0
    }
}
