//! The environment a tool child gets: nothing inherited.
//!
//! `exec.run` is the one tool that starts a program the model chose, and that program
//! used to inherit the harness's whole environment — including the provider key the
//! harness itself reads (`DSH_PET_HARNESS_API_KEY`) and every `*_SECRET`/`*_KEY` the
//! operator had exported. An approved `cmd`/`powershell`/`python` could print them, and
//! the tool output then travelled into the durable record, the blob and the next model
//! request (D4.5-A3).
//!
//! The rule is the one the upstream reference uses (`dim-agent-capabilities`:
//! `ProcessSpec.env` — "nothing is inherited", `command()` — `env_clear()` + explicit
//! `envs`): a child sees an **explicit allow-list** of variables Windows itself needs to
//! start a program, and a name that is credential-shaped is refused even if somebody
//! adds it to the list by accident.
//!
//! This module is also the single statement of what "credential-shaped" means: the verifier's
//! child (`pet-loop`'s `is_denied_env`) asks [`is_credential_shaped`] instead of keeping its own
//! copy of the tables, and builds its environment from [`exec_environment`] as `exec.run` does,
//! so a check's environment and a tool's environment cannot disagree about it. The verifier's
//! own exact-name denylist stays a **superset** applied on top (it may refuse more, never less).

/// Variables a Windows (and, where meaningful, POSIX) program needs to start, plus
/// explicitly named non-credential tool policy.
///
/// Compared case-insensitively, because the Windows environment block is. Everything
/// that is not listed is dropped — including `CARGO_*`, `RUST*`, interpreter identity
/// such as `PYTHONHOME`/`PYTHONPATH`/`PYTHONUSERBASE`, and `NODE_*` — which is exactly what
/// "the child does not inherit the harness's identity" means.
pub const ALLOWED_NAMES: &[&str] = &[
    // Windows: process start, shell, temp, profile, architecture.
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATH",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "PUBLIC",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "OS",
    // POSIX / WSL / msys tools that a workspace legitimately uses.
    "TMPDIR",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    // Explicit test-runner policy, not interpreter identity or a credential.
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
];

/// Names this list used to carry and no longer does.
///
/// They are machine and user **identity**, not capability: no build tool, interpreter or test
/// runner needs them to run, and each one was handed to whatever the model chose to execute —
/// which then travelled into the answer, the model's context and possibly a deliverable
/// (P-INJ-2). The list is kept as data so the decision is testable and so nobody re-adds one
/// by accident; `tests/h0_w9_env.rs` runs a real workspace workflow without them.
///
/// * `COMPUTERNAME`, `USERNAME`, `USERDOMAIN`, `SESSIONNAME` — the machine and the account.
/// * `HOME`, `USER`, `LOGNAME`, `SHELL` — the POSIX spelling of the same identity, which
///   msys tools derive from `USERPROFILE` when it is absent.
/// * `PWD` — the *harness's* working directory: it named the installation path of the product,
///   and a child started with its own `cwd` has no use for it.
pub const WITHDRAWN_NAMES: &[&str] = &[
    "COMPUTERNAME",
    "USERNAME",
    "USERDOMAIN",
    "SESSIONNAME",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PWD",
];

/// Naming conventions that mark a value as a credential.
///
/// Suffix-matched only, so ordinary names survive: `PATH`, `HOME`, `USERPROFILE` and
/// `APIKEY` are words, while `AGNES_API_KEY`, `GH_TOKEN` and `DB_PASSWORD` are not.
/// `_APIKEY` is one entry of its own because `_KEY` does not reach it: `MYTOOL_APIKEY` ends
/// with `KEY` but not with `_KEY`, and both spellings are in use.
const CREDENTIAL_SUFFIXES: &[&str] = &[
    "_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_APIKEY",
];

/// Names that are credentials without carrying one of [`CREDENTIAL_SUFFIXES`].
///
/// `KUBECONFIG` is why this list has to exist: it names the path of a file full of
/// credentials rather than a credential value, so no suffix rule can see it.
/// `AWS_SESSION_TOKEN` is listed as well even though `_TOKEN` already catches it, because a
/// name whose credential *meaning* is not in its spelling belongs on this list, and a reader
/// asking "is this name covered?" should find the answer here rather than derive it from a
/// suffix.
const CREDENTIAL_EXACT_NAMES: &[&str] = &["AWS_SESSION_TOKEN", "KUBECONFIG"];

/// Whether a variable name is one a tool child must never see, whatever the allow-list
/// says. The check is on the **name**, so a new secret an operator exports tomorrow is
/// covered without a code change.
///
/// This is the only statement of the rule. `exec.run`'s child is built from it, and the
/// verification child asks it instead of restating these tables — two copies is how the
/// tool child and the verifier came to disagree about `…_APIKEY` and `KUBECONFIG`, which a
/// check could read while a tool could not. A spelling changed here changes both children.
pub fn is_credential_shaped(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    CREDENTIAL_SUFFIXES
        .iter()
        .any(|suffix| upper.ends_with(suffix))
        || CREDENTIAL_EXACT_NAMES.contains(&upper.as_str())
}

fn is_allowed(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    ALLOWED_NAMES.contains(&upper.as_str())
}

/// The environment a `exec.run` child is spawned with.
///
/// Read from this process's environment and filtered, rather than rebuilt from scratch:
/// the values are the operator's real `PATH`/`TEMP`, which is what makes normal tools
/// work; only the **names** are restricted. Non-UTF-8 entries are skipped — a variable a
/// tool cannot read as text is not one it needs.
pub fn exec_environment() -> Vec<(String, String)> {
    let mut environment = Vec::new();
    for (name, value) in std::env::vars_os() {
        let (Ok(name), Ok(value)) = (name.into_string(), value.into_string()) else {
            continue;
        };
        if !is_allowed(&name) || is_credential_shaped(&name) {
            continue;
        }
        environment.push((name, value));
    }
    environment
}

/// A stable digest of the environment a child is given, for diagnostics.
///
/// Names and values are one-way hashed in sorted, case-folded name order. Each field is
/// length-prefixed as a byte sequence, so a value containing `=` or a newline cannot
/// fabricate an extra entry and collide with a different environment. Two children handed
/// the same environment have the same fingerprint and no value is copied into a record.
/// This is the fingerprint a verification result carries to explain a future divergence
/// between the verifier child and the `exec.run` contract.
pub fn environment_fingerprint(environment: &[(String, String)]) -> String {
    let mut entries: Vec<(String, &str)> = environment
        .iter()
        .map(|(name, value)| (name.to_ascii_uppercase(), value.as_str()))
        .collect();
    entries.sort_by(|left, right| left.0.cmp(&right.0).then_with(|| left.1.cmp(right.1)));
    let mut material = Vec::new();
    material.extend_from_slice(b"pet-exec-env/v2\n");
    for (name, value) in entries {
        material.extend_from_slice(&(name.len() as u64).to_be_bytes());
        material.extend_from_slice(name.as_bytes());
        material.extend_from_slice(&(value.len() as u64).to_be_bytes());
        material.extend_from_slice(value.as_bytes());
    }
    crate::canonical::sha256_digest(&material)
}

/// Key names whose values differ between the actual child environment and the expected
/// contract, compared case-insensitively as names only. Values never leave either
/// environment.
///
/// A key present on both sides with different values is a divergence even though the key
/// sets match; the diagnostic uses this to say `valueChanged=true` instead of reporting
/// `keyDiff ... none`.
pub fn environment_value_changed(
    actual: &[(String, String)],
    contract: &[(String, String)],
) -> Vec<String> {
    fn values_by_name(
        environment: &[(String, String)],
    ) -> std::collections::BTreeMap<String, Vec<String>> {
        let mut map: std::collections::BTreeMap<String, Vec<String>> =
            std::collections::BTreeMap::new();
        for (name, value) in environment {
            map.entry(name.to_ascii_uppercase())
                .or_default()
                .push(value.clone());
        }
        for values in map.values_mut() {
            values.sort();
        }
        map
    }
    let actual_values = values_by_name(actual);
    let contract_values = values_by_name(contract);
    let mut changed = std::collections::BTreeSet::new();
    for (name, values) in &actual_values {
        if let Some(expected) = contract_values.get(name) {
            if expected != values {
                changed.insert(name.clone());
            }
        }
    }
    changed.into_iter().collect()
}

/// Key names that differ between an actual child environment and the expected contract,
/// compared case-insensitively as names only. Values never leave either environment.
///
/// Returns `(added, withheld)`: names the actual child received that the contract does not
/// pass, and names the contract passes that the actual child was not given. Both lists are
/// sorted and upper-cased, so a diagnostic shows which side drifted without carrying any
/// value.
pub fn environment_key_diff(
    actual: &[(String, String)],
    contract: &[(String, String)],
) -> (Vec<String>, Vec<String>) {
    let actual_names: std::collections::BTreeSet<String> = actual
        .iter()
        .map(|(name, _)| name.to_ascii_uppercase())
        .collect();
    let contract_names: std::collections::BTreeSet<String> = contract
        .iter()
        .map(|(name, _)| name.to_ascii_uppercase())
        .collect();
    let added = actual_names.difference(&contract_names).cloned().collect();
    let withheld = contract_names.difference(&actual_names).cloned().collect();
    (added, withheld)
}

#[cfg(test)]
mod tests {
    use super::*;

    static ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn lock_env() -> std::sync::MutexGuard<'static, ()> {
        ENV_LOCK
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    #[test]
    fn the_allow_list_is_not_a_credential_list() {
        // Every listed name must survive the credential predicate: a name that is both
        // allowed and credential-shaped would be dead weight and a silent surprise.
        for name in ALLOWED_NAMES {
            assert!(
                !is_credential_shaped(name),
                "{name} is allow-listed but looks like a credential"
            );
        }
    }

    /// The rule as a table, because it is now the **only** statement of it: `exec.run`'s
    /// child and the verification child both ask this function, so a spelling that moves in
    /// or out of these tables changes two children at once.
    #[test]
    fn the_credential_rule_is_one_table() {
        // (name, credential-shaped)
        for (name, shaped) in [
            // The suffix families, both spellings.
            ("AGNES_API_KEY", true),
            ("agnes_api_key", true),
            ("MY_OWN_TOKEN", true),
            ("DSH_PET_HARNESS_API_KEY", true),
            ("AWS_SECRET_ACCESS_KEY", true),
            ("DB_PASSWORD", true),
            ("Prod_DB_Password", true),
            ("SOME_CREDENTIAL", true),
            ("SOME_CREDENTIALS", true),
            // `_APIKEY` is one word: `_KEY` does not reach it.
            ("MYTOOL_APIKEY", true),
            ("mytool_apikey", true),
            // The credentials whose spelling carries no credential suffix.
            ("AWS_SESSION_TOKEN", true),
            ("KUBECONFIG", true),
            ("kubeconfig", true),
            // Words, paths, and names that merely contain a credential word.
            ("PATH", false),
            ("HOME", false),
            ("USERPROFILE", false),
            ("APIKEY", false),
            ("SECRET_PATH", false),
            ("TOKEN_LIMIT", false),
            ("KUBECONFIG_PATH", false),
        ] {
            assert_eq!(is_credential_shaped(name), shaped, "{name}");
        }
    }

    #[test]
    fn the_child_environment_has_windows_basics_and_no_credentials() {
        let _lock = lock_env();
        // Two rules refuse these names to an `exec.run` child — they are not allow-listed,
        // and they are credential-shaped — so what this asserts is the outcome both rules
        // produce: the value never reaches the child. Which rule fired is the table test's
        // business.
        let refused = [
            "D45_TEST_SECRET",
            "D45_TEST_APIKEY",
            "MYTOOL_APIKEY",
            "KUBECONFIG",
        ];
        let saved: Vec<(String, Option<std::ffi::OsString>)> = refused
            .iter()
            .map(|name| ((*name).to_string(), std::env::var_os(*name)))
            .collect();
        for name in refused {
            std::env::set_var(name, "value");
        }
        std::env::set_var("D45_TEST_ALLOWED_PLAIN", "value");
        let environment = exec_environment();
        let names = environment
            .iter()
            .map(|(name, _)| name.to_ascii_uppercase())
            .collect::<Vec<_>>();
        assert!(
            names.contains(&"PATH".to_string()),
            "PATH must be passed through"
        );
        for name in refused {
            assert!(
                !names.iter().any(|present| present.as_str() == name),
                "{name} must never be passed to a child"
            );
        }
        assert!(
            !names
                .iter()
                .any(|name| name.contains("D45_TEST_ALLOWED_PLAIN")),
            "an unlisted name must not be inherited"
        );
        for (name, value) in saved {
            match value {
                Some(value) => std::env::set_var(&name, value),
                None => std::env::remove_var(&name),
            }
        }
    }

    #[test]
    fn pytest_plugin_isolation_choice_reaches_the_child() {
        let _lock = lock_env();
        let saved = std::env::var_os("PYTEST_DISABLE_PLUGIN_AUTOLOAD");
        std::env::set_var("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1");
        let environment = exec_environment();
        match saved {
            Some(value) => std::env::set_var("PYTEST_DISABLE_PLUGIN_AUTOLOAD", value),
            None => std::env::remove_var("PYTEST_DISABLE_PLUGIN_AUTOLOAD"),
        }
        assert!(environment
            .iter()
            .any(|(name, value)| name == "PYTEST_DISABLE_PLUGIN_AUTOLOAD" && value == "1"));
    }

    /// The identity variables were withdrawn, and the two lists cannot drift back together:
    /// a name that is allow-listed is handed over, so it may not also be a withdrawn one.
    #[test]
    fn machine_identity_is_not_handed_over() {
        let _lock = lock_env();
        let environment = exec_environment();
        let names = environment
            .iter()
            .map(|(name, _)| name.to_ascii_uppercase())
            .collect::<Vec<_>>();
        for withdrawn in WITHDRAWN_NAMES {
            assert!(
                !ALLOWED_NAMES.contains(withdrawn),
                "{withdrawn} is both allow-listed and withdrawn"
            );
            assert!(
                !names.iter().any(|name| name == withdrawn),
                "{withdrawn} reached the child"
            );
        }
        assert!(
            names.iter().any(|name| name == "USERPROFILE"),
            "the profile path is kept: build tools find their own configuration through it"
        );
    }

    /// Interpreter identity injected into the harness process is not handed to any child:
    /// the verifier uses this same environment, so it no longer sees a different Python
    /// user-site than `exec.run`.
    #[test]
    fn injected_python_identity_is_not_handed_over() {
        let _lock = lock_env();
        let names_to_guard = [
            "PYTHONUSERBASE",
            "PYTHONPATH",
            "PYTHONHOME",
            "DSH_PET_HARNESS_API_KEY",
        ];
        let saved: Vec<(String, Option<std::ffi::OsString>)> = names_to_guard
            .iter()
            .map(|name| ((*name).to_string(), std::env::var_os(name)))
            .collect();
        for name in names_to_guard {
            std::env::set_var(name, "injected-value");
        }
        let environment = exec_environment();
        for (name, value) in saved {
            match value {
                Some(value) => std::env::set_var(&name, value),
                None => std::env::remove_var(&name),
            }
        }
        let names = environment
            .iter()
            .map(|(name, _)| name.to_ascii_uppercase())
            .collect::<Vec<_>>();
        for refused in [
            "PYTHONUSERBASE",
            "PYTHONPATH",
            "PYTHONHOME",
            "DSH_PET_HARNESS_API_KEY",
        ] {
            assert!(
                !names.iter().any(|name| name == refused),
                "{refused} reached a child"
            );
        }
        assert!(names.iter().any(|name| name == "PATH"));
    }

    /// The diagnostic fingerprint is order- and case-insensitive over names, changes with a
    /// value, and the key diff names differences without copying either value.
    #[test]
    fn the_environment_diagnostic_is_stable_and_name_only() {
        let first = vec![
            ("Path".to_string(), "C:/bin".to_string()),
            ("TEMP".to_string(), "t".to_string()),
        ];
        let reordered = vec![
            ("TEMP".to_string(), "t".to_string()),
            ("PATH".to_string(), "C:/bin".to_string()),
        ];
        assert_eq!(
            environment_fingerprint(&first),
            environment_fingerprint(&reordered)
        );
        let changed = vec![
            ("PATH".to_string(), "C:/other".to_string()),
            ("TEMP".to_string(), "t".to_string()),
        ];
        assert_ne!(
            environment_fingerprint(&first),
            environment_fingerprint(&changed)
        );
        assert!(environment_value_changed(&first, &reordered).is_empty());
        assert_eq!(
            environment_value_changed(&first, &changed),
            vec!["PATH".to_string()]
        );
        let actual = vec![
            ("PATH".to_string(), "C:/bin".to_string()),
            (
                "EXTRA_TOOL_VAR".to_string(),
                "do-not-copy-this-value".to_string(),
            ),
        ];
        let (added, withheld) = environment_key_diff(&actual, &first);
        assert_eq!(added, vec!["EXTRA_TOOL_VAR".to_string()]);
        assert_eq!(withheld, vec!["TEMP".to_string()]);
        assert!(!format!("{added:?}{withheld:?}").contains("do-not-copy-this-value"));
    }

    /// A value containing the line separator and `NAME=` text cannot fabricate a second
    /// entry and collide with a different environment. The encoding is length-prefixed,
    /// so entry boundaries are part of the hashed material.
    #[test]
    fn the_environment_fingerprint_does_not_collide_across_entry_boundaries() {
        let first = vec![
            ("A".to_string(), "x\nB=y".to_string()),
            ("B".to_string(), "z".to_string()),
        ];
        let second = vec![
            ("A".to_string(), "x".to_string()),
            ("B".to_string(), "y\nB=z".to_string()),
        ];
        assert_ne!(
            environment_fingerprint(&first),
            environment_fingerprint(&second),
            "two different environments produced the same fingerprint"
        );
    }
}
