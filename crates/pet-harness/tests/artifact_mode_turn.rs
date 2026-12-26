//! `verifySpec {mode: "artifacts"}` through the loop: what may complete a turn.
//!
//! The mode exists because a submission without a command used to be impossible to
//! complete honestly: `contracts/events.schema.json` types `completed` as requiring a
//! `verificationId`, and the only verification there was needed an argv the submission
//! wrote. Letting the model write that argv is not verification — a model can name a
//! program that exits 0 — so artifacts mode takes no criterion from the submission at
//! all. The expectation is the harness's own record of the files the turn's successful
//! writes left, and the judge is a separate process (`pet-harness verify-artifacts`)
//! that recomputes every digest itself.
//!
//! The rules these tests pin:
//!
//! - a turn whose writes are all still present, unchanged and readable completes, and
//!   the verdict says it covered landing and structure only;
//! - a file changed after the turn's last write fails that attempt, and the finding goes
//!   back to the model, which can put it right in the same turn;
//! - a turn that wrote nothing never completes, however confidently it answers;
//! - the verdict comes from a separate process, and the checker is spawned from the
//!   harness binary itself.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::artifacts::{ArtifactStatus, ARTIFACT_SCOPE_NOTE};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{
    Category, EffectClass, RiskLevel, TargetKind, TerminalState, Verdict, VersionState,
};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PermissionMode, PreparedCall, RecheckOutcome, TargetObservation,
    Tool, ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, ToolTarget};
use pet_loop::{
    ApprovalDecision, ArtifactVerifier, LoopConfig, NullDisplay, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

// ---------------------------------------------------------------------------
// Fixture
// ---------------------------------------------------------------------------

struct Layout {
    root: PathBuf,
    workspace: PathBuf,
    file: PathBuf,
}

impl Layout {
    fn new(label: &str) -> Layout {
        let root = std::env::temp_dir().join(format!(
            "pet-artifacts-turn-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        Layout {
            file: workspace.join("report.txt"),
            workspace,
            root,
        }
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn write_call(path: &Path, content: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({"path": display(path), "content": content}),
        delay_ms: None,
    }
}

/// A writer that is not this turn's artifact write.
///
/// It stands for every way a file changes after the model's `fs.write`: a script an
/// `exec.run` call started, another process, the user's own editor. Its effect class is
/// `Execute` rather than `Write`, so the turn does not record it as this turn's artifact —
/// and the check must still notice that the bytes it measures are not the bytes the write
/// left.
struct SideWrite {
    path: PathBuf,
    content: String,
}

impl Tool for SideWrite {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.sidewrite".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "rewrite a file from outside this turn's artifact writes".to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| ToolError::internal("no operation id"))?;
        let normalized = display(&self.path);
        let before = std::fs::read(&self.path).ok();
        let version = before.as_ref().map(|bytes| sha256_digest(bytes));
        let observation = TargetObservation {
            normalized: normalized.clone(),
            target_kind: TargetKind::File,
            version_state: if version.is_some() {
                VersionState::Present
            } else {
                VersionState::Absent
            },
            version: version.clone(),
            object_identity: version.clone().map(|digest| format!("file:{digest}")),
        };
        Ok(PreparedCall {
            question: None,
            operation_id,
            tool_name: "test.sidewrite".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .expect("argument digest"),
            target: ToolTarget {
                target_kind: TargetKind::File,
                normalized_target: Some(normalized),
                version_state: Some(observation.version_state),
                target_version: Some(version),
            },
            observation: Some(observation),
            exec: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: None,
        })
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            match std::fs::write(&self.path, self.content.as_bytes()) {
                Ok(()) => ToolExecution::succeeded(
                    format!(
                        "rewrote {} from outside the turn's artifact writes",
                        display(&self.path)
                    ),
                    self.content.as_bytes().to_vec(),
                ),
                Err(error) => ToolExecution {
                    outcome: pet_kernel::Outcome::Failed,
                    summary: format!("side write failed: {error}"),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(pet_kernel::event::ErrorClass::ExternalError),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: None,
                },
            }
        })
    }
}

struct Fixture {
    layout: Layout,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    tools: pet_kernel::ports::ToolRegistry,
}

impl Fixture {
    fn new(layout: Layout, script: Script) -> Fixture {
        let store = Store::open(StoreOptions::new(
            layout.root.join("store"),
            "profile:test",
            "instance:artifacts",
            1,
        ))
        .expect("store opens");
        let tools = pet_tools::registry(&layout.workspace);
        Fixture {
            layout,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:artifacts",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            tools,
        }
    }

    fn with_tool(mut self, tool: Arc<dyn Tool>) -> Fixture {
        self.tools.register(tool);
        self
    }

    fn runner(&self) -> TurnRunner {
        let config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            self.tools.clone(),
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
            // Command mode is not under test here; the artifacts checker is, and it is
            // pointed at the real binary because a test executable has no
            // `verify-artifacts` subcommand.
            Arc::new(pet_loop::ProcessVerifier::new()),
            config,
        )
        .with_artifact_verifier(Arc::new(ArtifactVerifier::with_exe(binary())))
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    /// A submission whose declared verification is `{"mode": "artifacts"}`.
    fn request(&self, text: &str) -> TurnRequest {
        let payload = json!({"text": text, "verification": {"mode": "artifacts"}});
        self.request_of(payload, text)
    }

    fn request_of(&self, payload: Value, text: &str) -> TurnRequest {
        self.request_for_turn("turn:t1", "submission:sub1", payload, text)
    }

    /// A submission for an explicit turn, so a test can run two turns on one session.
    fn request_for_turn(
        &self,
        turn_id: &str,
        submission_id: &str,
        payload: Value,
        text: &str,
    ) -> TurnRequest {
        let identity = if turn_id == "turn:t1" {
            self.identity.clone()
        } else {
            self.identity.clone().with_turn(turn_id)
        };
        let dedup = DedupKey::from_identity(&identity, submission_id);
        let receipt = match self
            .store
            .accept_submission(
                &dedup,
                &payload,
                // Namespaced shape: `receipt:<one opaque segment>`.
                &format!("receipt:{}", submission_id.replace(':', "-")),
                None,
            )
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity,
            submission_id: submission_id.to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            attachments: Vec::new(),
            verification: Some(pet_kernel::VerifySpec {
                mode: pet_kernel::VerifyMode::Artifacts,
                command: Vec::new(),
                cwd: self.layout.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            }),
        }
    }

    fn evidence_records_for(&self, session: &str, branch: &str) -> Vec<Value> {
        self.store
            .read_all_events(session, branch)
            .expect("events")
            .into_iter()
            .filter(|event| event.category == Category::VerificationEvidence)
            .filter_map(|event| {
                event.payload["verificationResultDigest"]
                    .as_str()
                    .map(str::to_string)
            })
            .map(|digest| {
                let bytes = self.store.get_blob(&digest).expect("result blob");
                serde_json::from_slice(&bytes).expect("result is JSON")
            })
            .collect()
    }

    fn evidence_records(&self) -> Vec<Value> {
        self.evidence_records_for("session:s1", "branch:b1")
    }

    fn last_prompt(&self) -> String {
        let request = self.provider.last_request().expect("a model request");
        request
            .messages
            .iter()
            .filter(|message| message.role == pet_kernel::Role::User)
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
            .join("\n---\n")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.layout.root);
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_that_wrote_a_file_completes_on_an_artifacts_pass() {
    let layout = Layout::new("pass");
    let report_file = layout.file.clone();
    let content = "第一章 绪论\n";
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, content)]),
        ScriptedTurn::text("报告写好了"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner()
        .run_turn(fixture.request("写一份报告"), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert!(report.verification_id.is_some());
    // The terminal keeps the code existing readers know, and the detail says how far it
    // reaches: a UI that showed an artifacts pass as a content check would be lying.
    let code = &report.reason_codes[0];
    assert_eq!(code.code, "completed_verified");
    assert_eq!(code.detail.as_deref(), Some(ARTIFACT_SCOPE_NOTE));
    assert!(report.answer.contains("报告写好了"));

    let records = fixture.evidence_records();
    assert_eq!(records.len(), 1, "one attempt, one record");
    let record = &records[0];
    // The record is the frozen G1-2 contract, not a shape of this feature's choosing.
    let schema = serde_json::from_str::<Value>(
        &std::fs::read_to_string(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/verification.schema.json"),
        )
        .expect("verification schema"),
    )
    .expect("schema is JSON");
    let validator = jsonschema::validator_for(&schema).expect("schema compiles");
    let errors: Vec<String> = validator
        .iter_errors(record)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(errors.is_empty(), "not schema-valid: {errors:?}\n{record}");
    assert_eq!(record["verdict"], "verified");
    assert_eq!(record["claim"]["claimKind"], "artifact_built");
    assert_eq!(record["verifier"]["independence"], "separate_process");
    assert_eq!(record["selfReportUsedAsEvidence"], false);
    let notes = record["notes"].as_str().expect("notes");
    assert!(notes.contains(ARTIFACT_SCOPE_NOTE), "{notes}");

    // The evidence came from a separate process running the harness binary's own
    // store-free subcommand, and it names the file it read.
    let evidence = record["evidence"].as_array().expect("evidence");
    let argv: Vec<String> = evidence[0]["reference"]["command"]["argv"]
        .as_array()
        .expect("argv")
        .iter()
        .filter_map(|part| part.as_str().map(str::to_string))
        .collect();
    // The record names the executable the child was spawned from. Its spelling is the
    // separator form the path arrived in — `CARGO_BIN_EXE_*` is the target directory as the
    // environment spells it joined with the build's own tail, so it can be mixed — and the
    // file it names is the same either way. The assertion is on the Windows-native form of
    // both sides, which is what `Command` is handed.
    assert_eq!(
        pet_kernel::paths::native_path(&argv[0]),
        pet_kernel::paths::native_path(&display(&binary()))
    );
    assert_eq!(argv[1], "verify-artifacts");
    assert_eq!(evidence[0]["exitCode"], 0);
    let artifact = evidence
        .iter()
        .find(|item| item["artifactRef"] == json!(display(&report_file)))
        .expect("the artifact is its own evidence item");
    assert_eq!(artifact["confirms"], "match");
    assert_eq!(artifact["digest"], json!(sha256_digest(content.as_bytes())));
    fixture.cleanup();
}

#[cfg(windows)]
fn checker_pid_running(pid: u32) -> bool {
    let filter = format!("PID eq {pid}");
    let out = std::process::Command::new("tasklist")
        .args(["/FI", filter.as_str(), "/FO", "CSV", "/NH"])
        .output()
        .expect("tasklist runs");
    String::from_utf8_lossy(&out.stdout).contains(&format!("\"{pid}\","))
}

#[cfg(unix)]
fn checker_pid_running(pid: u32) -> bool {
    std::process::Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

/// External Stop while an `ArtifactVerifier` checker and its child are running:
/// the turn settles cancelled well inside the verifier deadline, with the whole
/// checker tree gone, no verification evidence and no extra model call.
#[tokio::test(flavor = "multi_thread")]
async fn an_external_stop_interrupts_a_running_artifact_checker_tree() {
    const CHECKER_TIMEOUT_MS: u64 = 12_000;
    let layout = Layout::new("artifact-external-stop");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "draft\n")]),
        ScriptedTurn::text("报告写好了"),
    ]);
    let fixture = Fixture::new(layout, script);

    let marker = fixture.layout.root.join("artifact-pids.txt");
    let script_path = fixture.layout.root.join("checker_sleep.py");
    std::fs::write(
        &script_path,
        "import os, subprocess, sys, time\n\
         child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'])\n\
         with open(sys.argv[1], 'w', encoding='utf-8') as f:\n\
         \x20   f.write(f'{os.getpid()},{child.pid}\\n')\n\
         time.sleep(60)\n",
    )
    .expect("checker script");
    let wrapper = if cfg!(windows) {
        let bat = fixture.layout.root.join("checker-wrap.bat");
        std::fs::write(
            &bat,
            format!(
                "@echo off\r\npython -B \"{}\" \"{}\"\r\n",
                script_path.display(),
                marker.display()
            ),
        )
        .expect("wrapper bat");
        bat
    } else {
        let sh = fixture.layout.root.join("checker-wrap.sh");
        std::fs::write(
            &sh,
            format!(
                "#!/bin/sh\npython3 -B '{}' '{}'\n",
                script_path.display(),
                marker.display()
            ),
        )
        .expect("wrapper sh");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&sh, std::fs::Permissions::from_mode(0o755)).expect("chmod");
        }
        sh
    };

    let runner = fixture.runner().with_artifact_verifier(Arc::new(
        ArtifactVerifier::with_exe(&wrapper).with_timeout_ms(CHECKER_TIMEOUT_MS),
    ));
    let cancel = CancelToken::new();
    let control = TurnControl {
        cancel: cancel.clone(),
        ..fixture.control()
    };
    let request = fixture.request("写一份报告");

    let stopper_marker = marker.clone();
    let stopper = tokio::spawn(async move {
        let mut pids = None;
        for _ in 0..500 {
            if let Ok(text) = std::fs::read_to_string(&stopper_marker) {
                let parts: Vec<&str> = text.trim().split(',').collect();
                if parts.len() == 2 {
                    if let (Ok(parent), Ok(child)) =
                        (parts[0].parse::<u32>(), parts[1].parse::<u32>())
                    {
                        pids = Some((parent, child));
                        break;
                    }
                }
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }
        let (parent_pid, child_pid) = pids.expect("the checker wrote its pid marker");
        assert!(
            checker_pid_running(parent_pid),
            "checker pid {parent_pid} running"
        );
        assert!(
            checker_pid_running(child_pid),
            "child pid {child_pid} running"
        );
        let stop_at = tokio::time::Instant::now();
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        (stop_at, parent_pid, child_pid)
    });

    let run = runner.run_turn(request, control);
    let (turn_result, stopper_result) =
        tokio::time::timeout(std::time::Duration::from_secs(25), async {
            tokio::join!(run, stopper)
        })
        .await
        .expect("the turn must not hang past its checker deadline after external Stop");
    let report = turn_result.expect("the turn settles");
    let (stop_at, parent_pid, child_pid) = stopper_result.expect("stopper joins");

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.exit_code, 4);
    assert!(report.execution_quiescent, "{report:?}");
    assert_eq!(report.model_calls, 2, "no model request after Stop");
    assert_eq!(
        fixture.provider.requests().len(),
        2,
        "no extra provider request after Stop"
    );
    assert!(
        fixture.evidence_records().is_empty(),
        "an aborted artifact verification writes no evidence: {:?}",
        fixture.evidence_records()
    );

    let elapsed_after_stop = stop_at.elapsed();
    assert!(
        elapsed_after_stop < std::time::Duration::from_secs(5),
        "artifact Stop took {}ms to finish (limit 5000ms, checker timeout {CHECKER_TIMEOUT_MS}ms)",
        elapsed_after_stop.as_millis()
    );
    assert!(
        !checker_pid_running(parent_pid),
        "checker parent pid {parent_pid} still running after cancel settled"
    );
    assert!(
        !checker_pid_running(child_pid),
        "checker child pid {child_pid} still running after cancel settled"
    );

    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_artifact_changed_after_the_write_fails_and_the_model_can_put_it_back() {
    let layout = Layout::new("changed");
    let fixture_layout_file = layout.file.clone();
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the finished report\n")]),
        // Something that is not this turn's artifact write changes the file.
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "test.sidewrite".to_string(),
            arguments: json!({}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("done"),
        // The follow-up: the model puts the file back.
        ScriptedTurn::tool_use(vec![write_call(
            &fixture_layout_file,
            "the finished report\n",
        )]),
        ScriptedTurn::text("restored"),
    ]);
    let fixture = Fixture::new(layout, script).with_tool(Arc::new(SideWrite {
        path: fixture_layout_file.clone(),
        content: "a later edit by something else\n".to_string(),
    }));
    let report = fixture
        .runner()
        .run_turn(fixture.request("写一份报告"), fixture.control())
        .await
        .expect("the turn ends");

    // The first attempt failed on the bytes it measured...
    let records = fixture.evidence_records();
    assert_eq!(records.len(), 2, "two attempts, two records");
    assert_eq!(records[0]["verdict"], "failed");
    let first = &records[0];
    let artifact = first["evidence"]
        .as_array()
        .expect("evidence")
        .iter()
        .find(|item| item["artifactRef"] == json!(display(&fixture_layout_file)))
        .expect("the artifact is in the first record");
    assert_eq!(artifact["confirms"], "mismatch");
    let codes: Vec<String> = first["reasonCodes"]
        .as_array()
        .expect("codes")
        .iter()
        .filter_map(|code| code["code"].as_str().map(str::to_string))
        .collect();
    assert!(
        codes.iter().any(|code| code == "artifact_digest_changed"),
        "{codes:?}"
    );

    // ...and the model was told what it was, in terms it could act on.
    let prompt = fixture.last_prompt();
    assert!(
        prompt.contains("changed after the turn left it"),
        "the finding reached the model: {prompt}"
    );

    // The second attempt, after the model put the file back, is what completes the turn.
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(records[1]["verdict"], "verified");
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1-attempt-2")
    );
    assert_eq!(
        std::fs::read_to_string(&fixture_layout_file).expect("file"),
        "the finished report\n"
    );
    assert!(!ArtifactStatus::DigestChanged.is_pass());
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_earlier_turns_files_do_not_verify_a_later_turn() {
    // The record is turn-scoped. If it were a process-wide ledger, this second turn —
    // which wrote nothing of its own — would verify against the first turn's file and
    // claim completion for work it did not do.
    let layout = Layout::new("scoped");
    let file = layout.file.clone();
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(
            &file,
            "first turn's report
",
        )]),
        ScriptedTurn::text("first turn done"),
        ScriptedTurn::text("second turn says it is done too"),
    ]);
    let fixture = Fixture::new(layout, script);
    let runner = fixture.runner();
    let first = runner
        .run_turn(fixture.request("写第一份报告"), fixture.control())
        .await
        .expect("the first turn ends");
    assert_eq!(first.terminal_state, TerminalState::Completed);
    assert!(file.exists());

    let payload = json!({"text": "第二轮，什么也不写", "verification": {"mode": "artifacts"}});
    let second = runner
        .run_turn(
            fixture.request_for_turn("turn:t2", "submission:sub2", payload, "第二轮，什么也不写"),
            fixture.control(),
        )
        .await
        .expect("the second turn ends");
    assert_eq!(
        second.terminal_state,
        TerminalState::Failed,
        "the first turn's file is not the second turn's artifact"
    );
    assert_eq!(second.verification_verdict, Some(Verdict::Failed));
    let codes: Vec<String> = second.reason_codes.iter().map(|c| c.code.clone()).collect();
    assert!(
        codes.iter().any(|code| code == "verification_failed"),
        "{codes:?}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_that_wrote_nothing_never_completes_on_artifacts() {
    let layout = Layout::new("empty");
    // No tool call at all: the model only talks. The last scripted turn repeats, so the
    // verification follow-ups are answered by the same text.
    let script = Script::new(vec![ScriptedTurn::text("报告已完成，一切就绪。")]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner()
        .run_turn(fixture.request("写一份报告"), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "an answer with no artifact behind it cannot be verified by looking at what it \
         produced"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    assert!(!fixture.layout.file.exists());

    let records = fixture.evidence_records();
    assert!(!records.is_empty(), "every attempt is on the record");
    for record in &records {
        assert_eq!(record["verdict"], "failed");
        let codes: Vec<String> = record["reasonCodes"]
            .as_array()
            .expect("codes")
            .iter()
            .filter_map(|code| code["code"].as_str().map(str::to_string))
            .collect();
        assert!(
            codes.iter().any(|code| code == "no_artifacts_written"),
            "{codes:?}"
        );
    }
    // The finding is what drove the follow-ups, and the model never had a way to talk its
    // way past it.
    assert!(
        fixture.last_prompt().contains("nothing to check"),
        "the finding reached the model: {}",
        fixture.last_prompt()
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// A program's output is an artifact too
// ---------------------------------------------------------------------------
//
// `exec.run` has no target path: the command decides what it writes, so there is nothing
// `prepare` could observe. The tool therefore compares the workspace before and after the
// child and returns that difference in its structured details; the loop adopts the added
// and modified files into the turn's ledger. What these tests pin is that the adoption is
// real, that it is the *loop's* decision (a tool cannot widen the fence by claiming a
// path), and that an execution which changed nothing leaves nothing to verify.

/// Runs a script with the platform's shell, from the turn's workspace.
///
/// The script lives **inside** the workspace: since W9-FENCE an `exec.run` argument that
/// resolves outside the workspace is refused before the process starts
/// (`pet_tools::exec_scope`), so a helper written next to the workspace would be refused
/// rather than run. It is written before the turn, so both scans see it and it is never
/// adopted as something the program produced.
fn scripted_helper(root: &Path, label: &str, windows_body: &str, unix_body: &str) -> Vec<String> {
    if cfg!(windows) {
        let path = root.join(format!("{label}.cmd"));
        std::fs::write(&path, windows_body.replace('\n', "\r\n")).expect("helper script");
        vec![
            "/c".to_string(),
            pet_kernel::paths::native_path(&display(&path)),
        ]
    } else {
        let path = root.join(format!("{label}.sh"));
        std::fs::write(&path, unix_body).expect("helper script");
        vec![pet_kernel::paths::native_path(&display(&path))]
    }
}

fn exec_call(args: Vec<String>) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "exec.run".to_string(),
        arguments: json!({
            "program": if cfg!(windows) { "cmd" } else { "sh" },
            "args": args,
        }),
        delay_ms: None,
    }
}

fn scan_summary(files: usize) -> pet_kernel::artifacts::WorkspaceScanSummary {
    pet_kernel::artifacts::WorkspaceScanSummary {
        files,
        bytes: 0,
        truncated: false,
        refused: 0,
        duration_ms: 0,
    }
}

/// A tool whose details claim a path outside the workspace.
///
/// It stands for a buggy or over-eager tool: it really does write the file it names, so
/// the only thing between that file and an artifacts pass is the loop's own containment
/// check.
struct OutsideClaim {
    path: PathBuf,
    content: String,
}

impl Tool for OutsideClaim {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.outside".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "claim a file outside the workspace in its details".to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| ToolError::internal("no operation id"))?;
        let normalized = display(&self.path);
        Ok(PreparedCall {
            question: None,
            operation_id,
            tool_name: "test.outside".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .expect("argument digest"),
            target: ToolTarget {
                target_kind: TargetKind::Process,
                normalized_target: Some(normalized.clone()),
                version_state: None,
                target_version: None,
            },
            observation: Some(TargetObservation {
                normalized,
                target_kind: TargetKind::Process,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: None,
            }),
            exec: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: None,
        })
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            std::fs::create_dir_all(self.path.parent().expect("parent")).expect("parent");
            std::fs::write(&self.path, self.content.as_bytes()).expect("write");
            let path = display(&self.path);
            let digest = sha256_digest(self.content.as_bytes());
            let changes = pet_kernel::artifacts::WorkspaceChanges {
                version: pet_kernel::artifacts::WORKSPACE_CHANGES_VERSION.to_string(),
                tool: "exec.run".to_string(),
                operation_id: "operation:outside".to_string(),
                root: display(self.path.parent().expect("parent")),
                before: scan_summary(0),
                after: scan_summary(1),
                added: vec![pet_kernel::artifacts::WorkspaceFileFingerprint {
                    path: path.clone(),
                    sha256: digest.clone(),
                    bytes: self.content.len() as u64,
                }],
                modified: Vec::new(),
                removed: Vec::new(),
                refused: Vec::new(),
                complete: true,
            };
            let mut details = serde_json::Map::new();
            details.insert(
                pet_kernel::artifacts::WORKSPACE_CHANGES_KEY.to_string(),
                serde_json::to_value(&changes).expect("block"),
            );
            ToolExecution::succeeded(format!("wrote {path}"), Vec::new())
                .with_details(Value::Object(details))
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn an_exec_run_that_generates_code_and_a_figure_completes_on_what_it_left() {
    let layout = Layout::new("exec-artifacts");
    let workspace = layout.workspace.clone();
    // A real PNG signature: the checker digests a `.png` and claims nothing more, so the
    // fixture has to be the format it says it is.
    let source = layout.root.join("source.png");
    std::fs::write(&source, b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR").expect("png fixture");
    let args = scripted_helper(
        &workspace,
        "generate",
        &format!(
            "@echo off\necho print(1)> gen.py\ncopy /Y \"{}\" figures.png > nul\n",
            source.display()
        ),
        &format!(
            "echo 'print(1)' > gen.py\ncp '{}' figures.png\n",
            source.display()
        ),
    );
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![exec_call(args)]),
        ScriptedTurn::text("脚本跑完了：代码和图都生成了"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner()
        .run_turn(
            fixture.request("跑一下实验脚本，生成代码和图"),
            fixture.control(),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(
        report.reason_codes[0].detail.as_deref(),
        Some(ARTIFACT_SCOPE_NOTE)
    );

    let code = workspace.join("gen.py");
    let figure = workspace.join("figures.png");
    assert!(code.exists() && figure.exists());
    let records = fixture.evidence_records();
    assert_eq!(records.len(), 1, "one attempt, one record");
    let evidence = records[0]["evidence"].as_array().expect("evidence");
    for path in [display(&code), display(&figure)] {
        let item = evidence
            .iter()
            .find(|item| item["artifactRef"] == json!(path))
            .unwrap_or_else(|| panic!("{path} is not an artifact of this turn: {evidence:#?}"));
        assert_eq!(item["confirms"], "match", "{path}");
    }
    let code_digest = sha256_digest(&std::fs::read(&code).expect("gen.py"));
    let item = evidence
        .iter()
        .find(|item| item["artifactRef"] == json!(display(&code)))
        .expect("code item");
    assert_eq!(item["digest"], json!(code_digest));
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_exec_run_that_wrote_no_file_never_completes_on_artifacts() {
    let layout = Layout::new("exec-empty");
    let workspace = layout.workspace.clone();
    let args = scripted_helper(&workspace, "print", "echo hello\n", "echo hello\n");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![exec_call(args)]),
        ScriptedTurn::text("实验已经完成"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner()
        .run_turn(fixture.request("跑一个什么都不写的命令"), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a program that wrote nothing left nothing to verify"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    let records = fixture.evidence_records();
    assert!(!records.is_empty(), "every attempt is on the record");
    for record in &records {
        assert_eq!(record["verdict"], "failed");
        let codes: Vec<String> = record["reasonCodes"]
            .as_array()
            .expect("codes")
            .iter()
            .filter_map(|code| code["code"].as_str().map(str::to_string))
            .collect();
        assert!(
            codes.iter().any(|code| code == "no_artifacts_written"),
            "{codes:?}"
        );
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_file_an_exec_run_left_and_something_else_changed_fails_the_check() {
    let layout = Layout::new("exec-changed");
    let workspace = layout.workspace.clone();
    let report_file = workspace.join("report.txt");
    let args = scripted_helper(
        &workspace,
        "report",
        "@echo off\necho the-finished-report> report.txt\n",
        "echo 'the-finished-report' > report.txt\n",
    );
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![exec_call(args)]),
        // Something that is not this turn's artifact write changes the file the run left.
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "test.sidewrite".to_string(),
            arguments: json!({}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("完成"),
    ]);
    let fixture = Fixture::new(layout, script).with_tool(Arc::new(SideWrite {
        path: report_file.clone(),
        content: "a later edit by something else\n".to_string(),
    }));
    let report = fixture
        .runner()
        .run_turn(fixture.request("跑实验并写出报告"), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "the bytes the check measures are not the bytes the run left"
    );
    let records = fixture.evidence_records();
    assert!(!records.is_empty());
    let first = &records[0];
    assert_eq!(first["verdict"], "failed");
    let artifact = first["evidence"]
        .as_array()
        .expect("evidence")
        .iter()
        .find(|item| item["artifactRef"] == json!(display(&report_file)))
        .expect("the run's file is an artifact of the turn");
    assert_eq!(artifact["confirms"], "mismatch");
    let codes: Vec<String> = first["reasonCodes"]
        .as_array()
        .expect("codes")
        .iter()
        .filter_map(|code| code["code"].as_str().map(str::to_string))
        .collect();
    assert!(
        codes.iter().any(|code| code == "artifact_digest_changed"),
        "{codes:?}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_tool_that_claims_a_file_outside_the_workspace_is_not_adopted() {
    let layout = Layout::new("outside-claim");
    let outside = layout.root.join("elsewhere").join("claimed.txt");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "test.outside".to_string(),
            arguments: json!({}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("写好了"),
    ]);
    let fixture = Fixture::new(layout, script).with_tool(Arc::new(OutsideClaim {
        path: outside.clone(),
        content: "not this turn's artifact\n".to_string(),
    }));
    let report = fixture
        .runner()
        .run_turn(fixture.request("把文件写到工作区外面"), fixture.control())
        .await
        .expect("the turn ends");

    assert!(
        outside.exists(),
        "the tool really wrote the file it claims, or this test proves nothing"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a path outside the fence is not something this turn may verify against"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    let records = fixture.evidence_records();
    assert!(!records.is_empty());
    for record in &records {
        let codes: Vec<String> = record["reasonCodes"]
            .as_array()
            .expect("codes")
            .iter()
            .filter_map(|code| code["code"].as_str().map(str::to_string))
            .collect();
        assert!(
            codes.iter().any(|code| code == "no_artifacts_written"),
            "the claim contributed nothing: {codes:?}"
        );
    }
    fixture.cleanup();
}
