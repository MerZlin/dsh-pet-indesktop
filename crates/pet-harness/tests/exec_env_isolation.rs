//! D4.5-A3: a tool child does not inherit the harness environment, and a credential a
//! tool happens to print never reaches the record, the next request or the UI.
//!
//! Two independent leaks, one fixture:
//!
//! 1. `exec.run` used to spawn with the harness's whole environment, so an approved
//!    `cmd`/`powershell`/`python` could print the provider key
//!    (`DSH_PET_HARNESS_API_KEY`) or any `*_SECRET` the operator exported. The child is
//!    now spawned with an explicit, non-sensitive allow-list (`pet_kernel::exec_env`),
//!    and this test reads the child's own environment back.
//! 2. Tool output is quoted in three more places (the durable event, the blob, the next
//!    provider request and the UI). A program that prints a credential-shaped string must
//!    come back redacted, with the fact that something was hidden kept visible.
//!
//! The scripted provider plays the model, so the `exec.run` calls happen for certain; the
//! assertions read the store (the record a client sees afterwards) and the provider's own
//! request log, not the tool's self-report.

use std::path::{Path, PathBuf};
#[cfg(windows)]
use std::process::Command;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Category;
#[cfg(windows)]
use pet_kernel::event::{Outcome, Verdict};
use pet_kernel::ports::PermissionMode;
#[cfg(windows)]
use pet_kernel::ports::{Tool, ToolContext, Verifier, VerifyContext, VerifyMode, VerifySpec};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};
#[cfg(windows)]
use pet_tools::ExecRun;

/// The environment is process-wide. Tests in this binary that set it take this lock so a
/// child spawned by one test cannot observe another test's injected interpreter paths.
static ENV_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

/// The marker the harness process carries as its provider key. Nothing a child prints
/// may contain it.
const ENV_MARKER: &str = "sk-d45-env-marker-0123456789abcdef";
/// An operator's own variable, named the way people name them.
const USER_MARKER: &str = "d45-user-value-42";
/// A credential-shaped string a program prints **by itself** (not from its environment).
const PRINTED_MARKER: &str = "sk-d45-printed-marker-fedcba9876543210";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-execenv-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// The script the model plays: dump the environment (child and grandchild), print a
/// credential-shaped string, then answer.
fn script_text(printed_path: &str) -> String {
    json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "exec.run",
                     "arguments": {"program": "cmd", "args": ["/c", "set"]}},
                    {"name": "exec.run",
                     "arguments": {"program": "cmd", "args": ["/c", "cmd", "/c", "set"]}},
                ],
            },
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "exec.run",
                     "arguments": {"program": "cmd",
                                   "args": ["/c", printed_path]}},
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
    })
    .to_string()
}

struct Fixture {
    root: PathBuf,
    store: Store,
    runner: TurnRunner,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

fn fixture(label: &str) -> Fixture {
    // The credential is in a file the program prints: the model's own arguments stay
    // ordinary, so this fixture measures the *output* path rather than "the model typed a
    // secret into the command".

    // The harness process carries the provider key in its environment — that is how the
    // provider adapter reads it, and it is exactly what must not reach a tool child.
    std::env::set_var("DSH_PET_HARNESS_API_KEY", ENV_MARKER);
    std::env::set_var("MY_OWN_SECRET", USER_MARKER);

    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("printed.txt"), PRINTED_MARKER).expect("printed note");
    std::fs::write(
        workspace.join("print.cmd"),
        "@type \"%~dp0printed.txt\"

",
    )
    .expect("print script");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:execenv",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    // The interpreter hard guard asks by default; answering it is the operator's explicit
    // grant (`--allow-interpreters` in production). This fixture is about what the child
    // inherits, not about whether it may run at all.
    policy.allow_interpreters = true;
    let script = Script::from_json(&script_text(&display(&workspace.join("print.cmd"))))
        .expect("the script parses");
    let provider = Arc::new(ScriptedProvider::new(script));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        interactive: false,
        ui_available: false,
        mode: PermissionMode::NonInteractive,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config,
    );
    let identity = Identity::new(
        "profile:test",
        "instance:execenv",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    Fixture {
        root,
        store,
        runner,
        provider,
        identity,
    }
}

impl Fixture {
    fn payloads(&self, category: Category) -> Vec<Value> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    }

    fn all_event_text(&self) -> String {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .map(|event| serde_json::to_string(&event.payload).unwrap_or_default())
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn last_request_text(&self) -> String {
        self.provider
            .last_request()
            .map(|request| serde_json::to_string(&request).unwrap_or_default())
            .unwrap_or_default()
    }

    /// The recorded output of an operation: a tool result carries a blob reference, so
    /// the assertions read the blob the record points at — that is what a client (and the
    /// next provider request) actually sees.
    fn tool_output_text(&self, payload: &Value) -> String {
        let mut text = serde_json::to_string(payload).unwrap_or_default();
        if let Some(digest) = payload["outputRef"]["digest"].as_str() {
            match self.store.get_blob(digest) {
                Ok(bytes) => {
                    text.push_str(&String::from_utf8_lossy(&bytes));
                }
                Err(error) => panic!("the recorded output blob is unreadable: {error}"),
            }
        }
        text
    }

    fn tool_outputs(&self) -> Vec<String> {
        self.payloads(Category::ToolResult)
            .iter()
            .map(|payload| self.tool_output_text(payload))
            .collect()
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn run(fixture: &Fixture, approvals: Arc<dyn ApprovalBroker>) -> pet_loop::TurnReport {
    let payload = json!({"text": "dump the environment, then print a credential-shaped string"});
    let dedup = pet_kernel::DedupKey::from_identity(&fixture.identity, "submission:sub1");
    let receipt = match fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:r1", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: fixture.identity.clone(),
        submission_id: "submission:sub1".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "dump the environment, then print a credential-shaped string".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals,
        steering: Arc::new(SharedSteering::new()),
    };
    fixture
        .runner
        .run_turn(request, control)
        .await
        .expect("the turn runs to a terminal")
}

#[tokio::test(flavor = "multi_thread")]
async fn a_tool_child_does_not_inherit_the_harness_environment() {
    let _env = ENV_LOCK.lock().await;
    let fixture = fixture("env");
    let _ = run(
        &fixture,
        Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
    )
    .await;

    let results = fixture.tool_outputs();
    assert!(
        results.len() >= 2,
        "the scripted model's exec calls were never recorded; categories: {:?}",
        fixture
            .store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .map(|event| event.category)
            .collect::<Vec<_>>()
    );
    let child = results[0].clone();
    // The child ran at all: the allow-list must not break a normal Windows tool.
    assert!(
        child.to_lowercase().contains("systemroot"),
        "the child lost the environment it needs to run: {}",
        child.chars().take(200).collect::<String>()
    );
    assert!(
        child.contains("PATH=") || child.contains("Path="),
        "PATH must survive the allow-list: {}",
        child.chars().take(200).collect::<String>()
    );
    // …and it does not see the harness key or the operator's own variable.
    assert!(
        !child.contains(ENV_MARKER),
        "the harness provider key reached an exec child ({} bytes of output)",
        child.len()
    );
    assert!(
        !child.contains(USER_MARKER),
        "an operator variable reached an exec child ({} bytes of output)",
        child.len()
    );
    // The grandchild (`cmd /c cmd /c set`) inherits the same cleaned environment.
    let grandchild = results[1].clone();
    assert!(!grandchild.contains(ENV_MARKER), "a grandchild saw the key");
    assert!(
        !grandchild.contains(USER_MARKER),
        "a grandchild saw the operator variable"
    );

    let events = fixture.all_event_text();
    let requests = fixture.last_request_text();
    for text in [&events, &requests] {
        assert!(
            !text.contains(ENV_MARKER),
            "the key reached the record/provider request"
        );
        assert!(
            !text.contains(USER_MARKER),
            "an operator variable reached the record/provider request"
        );
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_credential_a_program_prints_comes_back_redacted_and_says_so() {
    let _env = ENV_LOCK.lock().await;
    let fixture = fixture("printed");
    let _ = run(
        &fixture,
        Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
    )
    .await;

    let results = fixture.tool_outputs();
    let hidden = results
        .iter()
        .find(|text| text.contains("credential-shaped"))
        .cloned()
        .unwrap_or_else(|| {
            panic!(
                "nothing was redacted; tool results (truncated): {}",
                results
                    .iter()
                    .map(|text| text.chars().take(160).collect::<String>())
                    .collect::<Vec<_>>()
                    .join(" | ")
            )
        });
    assert!(
        !hidden.contains(PRINTED_MARKER),
        "a credential-shaped string the program printed reached the record: {hidden}"
    );
    let events = fixture.all_event_text();
    assert!(
        !events.contains(PRINTED_MARKER),
        "a printed credential reached the durable record; offending event: {}",
        events
            .lines()
            .find(|line| line.contains(PRINTED_MARKER))
            .map(|line| line.chars().take(600).collect::<String>())
            .unwrap_or_default()
    );
    assert!(
        !fixture.last_request_text().contains(PRINTED_MARKER),
        "a printed credential reached the next provider request"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// One environment contract for `exec.run` and the independent verifier child
// ---------------------------------------------------------------------------

/// Saves variables this test changes and puts them back on drop, so an injected
/// interpreter path never leaks into another test in this binary.
#[cfg(windows)]
struct EnvRestore {
    saved: Vec<(String, Option<std::ffi::OsString>)>,
}

#[cfg(windows)]
impl EnvRestore {
    fn new(names: &[&str]) -> EnvRestore {
        EnvRestore {
            saved: names
                .iter()
                .map(|name| ((*name).to_string(), std::env::var_os(name)))
                .collect(),
        }
    }

    fn set(&self, name: &str, value: &str) {
        std::env::set_var(name, value);
    }

    fn remove(&self, name: &str) {
        std::env::remove_var(name);
    }
}

#[cfg(windows)]
impl Drop for EnvRestore {
    fn drop(&mut self) {
        for (name, value) in &self.saved {
            match value {
                Some(value) => std::env::set_var(name, value),
                None => std::env::remove_var(name),
            }
        }
    }
}

#[cfg(windows)]
fn working_python() -> String {
    for candidate in ["python", "python3"] {
        if Command::new(candidate)
            .args(["-c", "import sys"])
            .output()
            .map(|output| output.status.success())
            .unwrap_or(false)
        {
            return candidate.to_string();
        }
    }
    panic!("this test runs a real Python/pytest command and needs Python on PATH");
}

#[cfg(windows)]
fn python_stdout(program: &str, args: &[&str], userbase: Option<&Path>) -> String {
    let mut command = Command::new(program);
    command
        .args(args)
        .env_remove("PYTHONPATH")
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONNOUSERSITE");
    match userbase {
        Some(path) => {
            command.env("PYTHONUSERBASE", display(path));
        }
        None => {
            command.env_remove("PYTHONUSERBASE");
        }
    }
    let output = command.output().expect("python runs");
    assert!(
        output.status.success(),
        "python {args:?} failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8_lossy(&output.stdout).trim().to_string()
}

#[cfg(windows)]
fn exec_context(workspace: &Path) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:test",
            "instance:envparity",
            1,
            "backend:local-harness",
            "session:envparity",
            "branch:envparity",
        )
        .with_turn("turn:envparity")
        .with_operation("operation:envparity"),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

#[cfg(windows)]
async fn run_exec(workspace: &Path, args: Vec<String>) -> pet_kernel::ports::ToolExecution {
    let ctx = exec_context(workspace);
    let prepared = ExecRun
        .prepare(
            &json!({"program": "python", "args": args, "cwd": display(workspace)}),
            &ctx,
        )
        .expect("the exec.run call prepares inside the workspace");
    ExecRun.execute(&prepared, ctx, CancelToken::new()).await
}

#[cfg(windows)]
fn verification_context(workspace: &Path, args: Vec<String>) -> VerifyContext {
    let mut command = vec!["python".to_string()];
    command.extend(args);
    VerifyContext {
        turn_id: "turn:envparity".to_string(),
        verification_id: "verification:envparity".to_string(),
        workspace_root: workspace.to_path_buf(),
        spec: VerifySpec {
            mode: VerifyMode::Command,
            command,
            cwd: workspace.to_path_buf(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
        },
        target: Identity::new(
            "profile:test",
            "instance:envparity",
            1,
            "backend:local-harness",
            "session:envparity",
            "branch:envparity",
        )
        .with_turn("turn:envparity"),
        cancel: CancelToken::new(),
    }
}

/// The counterexample from scenario 10: the harness process carries `PYTHONUSERBASE`,
/// `PYTHONPATH` and `PYTHONHOME`. `exec.run` drops them through `exec_env`; the verifier
/// used to inherit them, so the same `python -m pytest` command passed in the tool child
/// and failed with a shadowed `platformdirs.pytest_plugin` in the verification child.
///
/// After one shared environment contract both children see the same environment, the
/// same Python user-site, and the same pytest result — while credential-shaped variables
/// stay out of both.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread")]
async fn exec_run_and_verifier_share_one_environment_and_one_pytest_result() {
    let _env_lock = ENV_LOCK.lock().await;
    let python = working_python();
    let root = temp_root("env-parity");
    let workspace = root.join("workspace");
    let appdata = root.join("appdata");
    let userbase = root.join("userbase");
    let pythonpath = root.join("injected-pythonpath");
    std::fs::create_dir_all(&appdata).expect("appdata");
    std::fs::create_dir_all(&userbase).expect("userbase");
    std::fs::create_dir_all(&pythonpath).expect("pythonpath dir");

    // The working interpreter's prefix: a valid PYTHONHOME, so the injected variable can be
    // observed by the child probe rather than making the verifier child unstartable.
    let prefix = python_stdout(&python, &["-c", "import sys; print(sys.prefix)"], None);
    // A broken `platformdirs` in the injected user-site: it shadows the real package under
    // pytest's entry-point autoload (the exact scenario 10 failure), it has no
    // `pytest_plugin` module, and it is what the verifier used to inherit.
    let user_site = PathBuf::from(python_stdout(
        &python,
        &["-c", "import site; print(site.getusersitepackages())"],
        Some(&userbase),
    ));
    std::fs::create_dir_all(user_site.join("platformdirs")).expect("shadow package");
    std::fs::write(
        user_site.join("platformdirs").join("__init__.py"),
        "__version__ = '0.0-injected-shadow'\n",
    )
    .expect("shadow module");
    std::fs::write(
        pythonpath.join("injected_marker.py"),
        "MARKER = 'from-injected-pythonpath'\n",
    )
    .expect("injected marker module");

    std::fs::write(
        workspace.join("calc.py"),
        "def discount(price, pct):\n    return price - price * pct / 100\n",
    )
    .expect("calc.py");
    std::fs::write(
        workspace.join("test_calc.py"),
        "from calc import discount\n\n\ndef test_discount():\n    assert discount(200, 10) == 180.0\n",
    )
    .expect("test_calc.py");
    std::fs::write(
        workspace.join("probe.py"),
        r#"import importlib.util, json, os, site, sys

out = sys.argv[1]
data = {
    "env": {
        key: os.environ[key]
        for key in (
            "PYTHONUSERBASE",
            "PYTHONPATH",
            "PYTHONHOME",
            "APPDATA",
            "USERPROFILE",
        )
        if key in os.environ
    },
    "user_site": site.getusersitepackages(),
    "prefix": sys.prefix,
    "injected_marker_importable": importlib.util.find_spec("injected_marker") is not None,
    "credential_names_present": sorted(
        key
        for key in ("DSH_PET_HARNESS_API_KEY", "MY_OWN_SECRET")
        if key in os.environ
    ),
    "sys_path": sys.path,
}
with open(out, "w", encoding="utf-8") as handle:
    json.dump(data, handle, sort_keys=True)
"#,
    )
    .expect("probe.py");

    let restore = EnvRestore::new(&[
        "APPDATA",
        "PYTHONUSERBASE",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONNOUSERSITE",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "DSH_PET_HARNESS_API_KEY",
        "MY_OWN_SECRET",
    ]);
    restore.remove("PYTHONNOUSERSITE");
    restore.remove("PYTEST_DISABLE_PLUGIN_AUTOLOAD");
    restore.set("APPDATA", &display(&appdata));
    restore.set("PYTHONUSERBASE", &display(&userbase));
    restore.set("PYTHONPATH", &display(&pythonpath));
    restore.set("PYTHONHOME", &prefix);
    restore.set("DSH_PET_HARNESS_API_KEY", ENV_MARKER);
    restore.set("MY_OWN_SECRET", USER_MARKER);

    // 1. The same Python probe through both children: environments and user-site must match.
    let exec_probe = run_exec(
        &workspace,
        vec!["probe.py".to_string(), "probe-exec.json".to_string()],
    )
    .await;
    assert_eq!(
        exec_probe.outcome,
        Outcome::Succeeded,
        "the exec.run probe did not run: {exec_probe:?}"
    );
    let verifier_probe = ProcessVerifier::with_timeout_ms(30_000)
        .verify(verification_context(
            &workspace,
            vec!["probe.py".to_string(), "probe-verify.json".to_string()],
        ))
        .await
        .expect("the verifier probe ran");
    assert_eq!(
        verifier_probe.verdict,
        Verdict::Verified,
        "the verifier probe failed: {}",
        verifier_probe.result
    );
    let exec_probe_json: Value = serde_json::from_str(
        &std::fs::read_to_string(workspace.join("probe-exec.json")).expect("exec probe file"),
    )
    .expect("exec probe JSON");
    let verifier_probe_json: Value = serde_json::from_str(
        &std::fs::read_to_string(workspace.join("probe-verify.json")).expect("verifier probe file"),
    )
    .expect("verifier probe JSON");
    assert_eq!(
        exec_probe_json, verifier_probe_json,
        "exec.run and the verification child saw different environments or Python user-sites"
    );
    for injected in ["PYTHONUSERBASE", "PYTHONPATH", "PYTHONHOME"] {
        assert!(
            exec_probe_json["env"].get(injected).is_none(),
            "{injected} reached a child: {exec_probe_json}"
        );
    }
    assert_eq!(
        exec_probe_json["injected_marker_importable"],
        json!(false),
        "the injected PYTHONPATH reached Python: {exec_probe_json}"
    );
    assert_eq!(
        exec_probe_json["credential_names_present"],
        json!([]),
        "a credential-shaped variable reached a child: {exec_probe_json}"
    );
    assert!(
        !exec_probe_json.to_string().contains(ENV_MARKER)
            && !exec_probe_json.to_string().contains(USER_MARKER),
        "a credential value reached a probe: {exec_probe_json}"
    );

    // 2. The same `python -m pytest test_calc.py` command: one pass in both children.
    let pytest_args = vec![
        "-m".to_string(),
        "pytest".to_string(),
        "test_calc.py".to_string(),
    ];
    let exec_pytest = run_exec(&workspace, pytest_args.clone()).await;
    assert_eq!(
        exec_pytest.outcome,
        Outcome::Succeeded,
        "exec.run's pytest did not pass: {exec_pytest:?}"
    );
    let exec_pytest_text =
        String::from_utf8_lossy(exec_pytest.output.as_deref().unwrap_or_default()).to_string();
    assert!(
        exec_pytest_text.contains("passed"),
        "exec.run's pytest output: {exec_pytest_text}"
    );
    let verifier_pytest = ProcessVerifier::with_timeout_ms(30_000)
        .verify(verification_context(&workspace, pytest_args))
        .await
        .expect("the verifier pytest ran");
    assert_eq!(
        verifier_pytest.verdict,
        Verdict::Verified,
        "the verifier's pytest did not pass in the same environment: {}",
        verifier_pytest.result
    );
    let verifier_record = serde_json::to_string(&verifier_pytest.result).expect("result JSON");
    assert!(
        !verifier_record.contains(ENV_MARKER) && !verifier_record.contains(USER_MARKER),
        "a credential value reached the verification record"
    );
    for expected in [
        "environment contract=pet-kernel/exec_env",
        "keyDiff vs exec.run contract: none",
    ] {
        assert!(
            verifier_record.contains(expected),
            "the verification result carries no environment diagnostics ({expected}): {verifier_record}"
        );
    }

    drop(restore);
    let _ = std::fs::remove_dir_all(&root);
}
