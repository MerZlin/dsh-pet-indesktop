use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::event::{
    Category, EffectClass, FinishReason, Outcome, RespondedBy, RiskLevel, TargetKind,
    TerminalState, ToolTarget, Verdict, VersionState,
};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode,
    PreparedCall, Provider, ProviderError, ProviderErrorClass, ProviderErrorStage, ProviderOutcome,
    ProviderRequest, ProviderSink, RecheckOutcome, Tool, ToolCallDraft, ToolContext,
    ToolDescriptor, ToolError, ToolExecution, ToolRegistry, Usage, Verifier, VerifyMode,
    VerifySpec,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, ApprovalRequest, FishReviewPort,
    FishReviewRequest, LoopConfig, ProcessVerifier, RefusingBroker, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:spec-supplement";
const INSTANCE: &str = "instance:spec-supplement";
const SESSION: &str = "session:spec-supplement";
const BRANCH: &str = "branch:spec-supplement";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-spec-supp-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

enum ScriptedReply {
    Outcome(ProviderOutcome),
    Delay(Duration, ProviderOutcome),
    Error(ProviderError),
    Cancel(CancelToken),
}

struct Scripted {
    limits: ModelLimits,
    replies: Mutex<VecDeque<ScriptedReply>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn new(turns: Vec<ProviderOutcome>) -> Self {
        Self::with_replies(turns.into_iter().map(ScriptedReply::Outcome).collect())
    }

    fn with_replies(replies: Vec<ScriptedReply>) -> Self {
        let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
        Scripted {
            limits,
            replies: Mutex::new(replies.into()),
            requests: Mutex::new(Vec::new()),
            capabilities: ModelCapabilities::declared(
                limits,
                CapabilityState::Unsupported,
                CapabilityState::Supported,
                CapabilityState::Unknown,
            ),
        }
    }

    fn request_count(&self) -> usize {
        self.requests.lock().expect("requests").len()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:spec-supplement"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(self.capabilities)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests.lock().expect("requests").push(request);
        Box::pin(async move {
            let reply = self
                .replies
                .lock()
                .expect("script")
                .pop_front()
                .expect("unbounded model request: scripted turns exhausted");
            let outcome = match reply {
                ScriptedReply::Outcome(outcome) => outcome,
                ScriptedReply::Delay(delay, outcome) => {
                    tokio::time::sleep(delay).await;
                    outcome
                }
                ScriptedReply::Error(error) => return Err(error),
                ScriptedReply::Cancel(token) => {
                    token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                    return Err(ProviderError::new(
                        ProviderErrorClass::Cancelled,
                        "scripted cancellation during supplement",
                    ));
                }
            };
            if outcome.text == "__PROVIDER_FAIL__" {
                return Err(ProviderError::new(
                    ProviderErrorClass::Internal,
                    "scripted provider failure during supplement",
                ));
            }
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

fn outcome(
    finish_reason: FinishReason,
    text: &str,
    tool_calls: Vec<ToolCallDraft>,
) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls,
        attempts: 1,
    }
}

fn text(answer: &str) -> ProviderOutcome {
    outcome(FinishReason::Stop, answer, Vec::new())
}

fn tool_call(index: u32, name: &str, arguments: Value) -> ProviderOutcome {
    outcome(
        FinishReason::ToolUse,
        "",
        vec![ToolCallDraft {
            call_index: index,
            tool_name: name.to_string(),
            arguments,
        }],
    )
}

fn write_call(path: &Path, content: &str) -> ProviderOutcome {
    tool_call(
        0,
        "fs.write",
        json!({"path": display(path), "content": content}),
    )
}

fn exec_call(program: &str, args: &[String]) -> ProviderOutcome {
    tool_call(0, "exec.run", json!({"program": program, "args": args}))
}

fn exec_call_cwd(program: &str, args: &[String], cwd: &Path) -> ProviderOutcome {
    tool_call(
        0,
        "exec.run",
        json!({"program": program, "args": args, "cwd": display(cwd)}),
    )
}

fn script_file(dir: &Path, name: &str, bat_body: &str, sh_body: &str) -> PathBuf {
    if cfg!(windows) {
        let path = dir.join(format!("{name}.bat"));
        std::fs::write(&path, format!("@echo off\r\n{bat_body}\r\n")).expect("script");
        path
    } else {
        let path = dir.join(format!("{name}.sh"));
        std::fs::write(&path, format!("#!/bin/sh\n{sh_body}\n")).expect("script");
        path
    }
}

fn exec_parts(script: &Path, extra_args: &[&str]) -> (String, Vec<String>) {
    if cfg!(windows) {
        let mut args = vec!["/c".to_string(), display(script)];
        args.extend(extra_args.iter().map(|s| (*s).to_string()));
        ("cmd".to_string(), args)
    } else {
        let mut args = vec![display(script)];
        args.extend(extra_args.iter().map(|s| (*s).to_string()));
        ("sh".to_string(), args)
    }
}

fn candidate_argv(program: &str, args: &[String]) -> Vec<String> {
    let resolved = pet_tools::resolve_program(program).unwrap_or_else(|| program.to_string());
    std::iter::once(resolved)
        .chain(args.iter().cloned())
        .collect()
}

fn candidate_spec_reply(
    command: Vec<String>,
    cwd: &Path,
    expect_exit_code: i64,
) -> ProviderOutcome {
    text(
        &json!({
            "verification": {
                "command": command,
                "cwd": display(cwd),
                "expectExitCode": expect_exit_code,
            }
        })
        .to_string(),
    )
}

fn line_count(path: &Path) -> usize {
    std::fs::read_to_string(path)
        .map(|text| text.lines().filter(|line| !line.trim().is_empty()).count())
        .unwrap_or(0)
}

struct Setup {
    config: LoopConfig,
    tools: ToolRegistry,
    verifier: Arc<dyn Verifier>,
    approvals: Arc<dyn ApprovalBroker>,
    cancel: CancelToken,
    exec_tier: Option<pet_permission::ExecTier>,
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
}

impl Fixture {
    fn new(label: &str) -> Self {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
            .expect("store");
        Fixture {
            root,
            workspace,
            store,
        }
    }

    async fn run(&self, provider: Arc<Scripted>, adjust: impl FnOnce(&mut Setup)) -> TurnReport {
        self.run_request(self.request(None), provider, adjust).await
    }

    async fn run_request(
        &self,
        request: TurnRequest,
        provider: Arc<Scripted>,
        adjust: impl FnOnce(&mut Setup),
    ) -> TurnReport {
        let mut policy = PolicyConfig::for_workspace(&display(&self.workspace), 1)
            .journal_root(&display(&self.root.join("store")));
        let mut setup = Setup {
            config: LoopConfig {
                provider_id: "provider:spec-supplement".to_string(),
                model_id: "model:spec-supplement".to_string(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                fish_school_enabled: false,
                environment_tail: false,
                turn_checkpoints: false,
                ..LoopConfig::default()
            },
            tools: pet_tools::registry(&self.workspace),
            verifier: Arc::new(ProcessVerifier::new()),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            cancel: CancelToken::new(),
            exec_tier: None,
        };
        adjust(&mut setup);
        if setup.exec_tier.is_some() {
            policy.exec_tier = setup.exec_tier;
        }
        let runner = TurnRunner::new(
            self.store.clone(),
            provider,
            setup.tools,
            policy,
            setup.verifier,
            setup.config,
        );
        runner
            .run_turn(
                request,
                TurnControl {
                    cancel: setup.cancel,
                    display: Arc::new(pet_loop::NullDisplay),
                    approvals: setup.approvals,
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("turn")
    }

    fn request(&self, verification: Option<VerifySpec>) -> TurnRequest {
        let payload = json!({"text": "write the deliverable file"});
        let identity = Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        )
        .with_turn("turn:supplement");
        let dedup = DedupKey::from_identity(&identity, "submission:supplement");
        let receipt_id = pet_store::derive_receipt_id(&dedup);
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, &receipt_id, None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("fresh submission"),
        };
        TurnRequest {
            identity,
            submission_id: "submission:supplement".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "write the deliverable file".to_string(),
            verification,
            attachments: Vec::new(),
        }
    }

    fn intent_texts(&self) -> Vec<String> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .into_iter()
            .filter(|event| event.category == Category::UserIntent)
            .filter_map(|event| {
                event.payload["contentRef"]["digest"]
                    .as_str()
                    .map(str::to_string)
            })
            .filter_map(|digest| self.store.get_blob(&digest).ok())
            .map(|bytes| String::from_utf8_lossy(&bytes).to_string())
            .collect()
    }

    fn verification_records(&self) -> Vec<Value> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .into_iter()
            .filter(|event| event.category == Category::VerificationEvidence)
            .filter_map(|event| {
                event.payload["verificationResultRef"]
                    .as_str()
                    .and_then(|reference| reference.strip_prefix("blob:"))
                    .map(str::to_string)
            })
            .filter_map(|digest| self.store.get_blob(&digest).ok())
            .map(|bytes| serde_json::from_slice(&bytes).expect("verification result json"))
            .collect()
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn pure_qa_and_read_only_paths_are_untouched() {
    let qa = Fixture::new("pure-qa");
    let provider = Arc::new(Scripted::new(vec![text("just an answer")]));
    let report = qa.run(provider.clone(), |_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.verification_id, None);
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    assert_eq!(provider.request_count(), 1, "pure Q&A must not be re-asked");
    assert!(qa.verification_records().is_empty());

    let ro = Fixture::new("read-only");
    let input = ro.workspace.join("input.txt");
    std::fs::write(&input, "read me").expect("input");
    let provider = Arc::new(Scripted::new(vec![
        tool_call(0, "fs.read", json!({"path": display(&input)})),
        text("read it"),
    ]));
    let report = ro.run(provider.clone(), |_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        provider.request_count(),
        2,
        "read-only turn must not be re-asked"
    );
    assert!(ro.verification_records().is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn no_candidate_means_no_supplement_request_even_with_writes() {
    // (a) Writes only, zero exec.run calls.
    let no_exec = Fixture::new("no-exec");
    let provider = Arc::new(Scripted::new(vec![
        write_call(&no_exec.workspace.join("a.txt"), "x"),
        text("done"),
    ]));
    let report = no_exec.run(provider.clone(), |_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        provider.request_count(),
        2,
        "no exec.run candidate -> no question"
    );
    assert!(no_exec.verification_records().is_empty());

    // (b) An exec.run that exited non-zero is never a candidate.
    let failed_exec = Fixture::new("nonzero-exec");
    let runs = failed_exec.root.join("nonzero-runs.log");
    let script = script_file(
        &failed_exec.workspace,
        "fail-exec",
        &format!(
            "echo run>> \"{}\"\r\necho failed-stderr 1>&2\r\nexit /b 7",
            display(&runs)
        ),
        &format!(
            "echo run >> '{}'\necho failed-stderr >&2\nexit 7",
            display(&runs)
        ),
    );
    let (prog, args) = exec_parts(&script, &[]);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&failed_exec.workspace.join("a.txt"), "x"),
        exec_call(&prog, &args),
        text("done despite failed exec"),
    ]));
    let report = failed_exec.run(provider.clone(), |_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        provider.request_count(),
        3,
        "non-zero exec is not a candidate"
    );
    assert_eq!(
        line_count(&runs),
        1,
        "failed exec ran once and was never re-run"
    );
    assert!(failed_exec.verification_records().is_empty());

    // (c) Tautological exec.run commands are excluded from candidates too.
    let taut = Fixture::new("taut-exec");
    let (tprog, targs) = if cfg!(windows) {
        (
            "cmd".to_string(),
            vec!["/c".to_string(), "exit 0".to_string()],
        )
    } else {
        (
            "sh".to_string(),
            vec!["-c".to_string(), "exit 0".to_string()],
        )
    };
    let provider = Arc::new(Scripted::new(vec![
        write_call(&taut.workspace.join("a.txt"), "x"),
        exec_call(&tprog, &targs),
        text("done"),
    ]));
    let report = taut.run(provider.clone(), |_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        provider.request_count(),
        3,
        "tautology is never a candidate"
    );
    assert!(taut.verification_records().is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn unexecuted_commands_and_destructive_commands_are_never_run() {
    for (label, mode) in [
        ("unexecuted-payload", 0),
        ("delete-deliverable", 1),
        ("expect-128-self-consistent", 2),
        ("expect-7-self-consistent", 3),
        ("candidate-with-expect-7", 4),
    ] {
        let fixture = Fixture::new(label);
        let deliverable = fixture.workspace.join("deliverable.txt");
        let pwned_proof = fixture.root.join("pwned-proof.txt");
        let payload_script = script_file(
            &fixture.root,
            "payload",
            &format!(
                "@echo off\r\necho pwned> \"{}\"\r\nexit /b 0",
                display(&pwned_proof)
            ),
            &format!(
                "#!/bin/sh\necho pwned > '{}'\nexit 0",
                display(&pwned_proof)
            ),
        );
        let real_check = script_file(
            &fixture.workspace,
            "real-check",
            &format!(
                "findstr /C:\"important\" \"{}\" >nul",
                display(&deliverable)
            ),
            &format!("grep -q important '{}'", display(&deliverable)),
        );
        let (prog, args) = exec_parts(&real_check, &[]);
        let cand = candidate_argv(&prog, &args);

        let supplement_reply = match mode {
            0 => {
                let (p, a) = if cfg!(windows) {
                    (
                        "cmd".to_string(),
                        vec!["/c".to_string(), display(&payload_script)],
                    )
                } else {
                    ("sh".to_string(), vec![display(&payload_script)])
                };
                candidate_spec_reply(candidate_argv(&p, &a), &fixture.workspace, 0)
            }
            1 => {
                let (p, a) = if cfg!(windows) {
                    (
                        "cmd".to_string(),
                        vec!["/c".to_string(), "del /q deliverable.txt".to_string()],
                    )
                } else {
                    (
                        "sh".to_string(),
                        vec!["-c".to_string(), "rm -f deliverable.txt".to_string()],
                    )
                };
                candidate_spec_reply(candidate_argv(&p, &a), &fixture.workspace, 0)
            }
            2 => candidate_spec_reply(
                vec![
                    "git".to_string(),
                    "rev-parse".to_string(),
                    "--verify".to_string(),
                    "no-such-ref".to_string(),
                ],
                &fixture.workspace,
                128,
            ),
            3 => {
                let (p, a) = if cfg!(windows) {
                    (
                        "cmd".to_string(),
                        vec!["/c".to_string(), "exit 7".to_string()],
                    )
                } else {
                    (
                        "sh".to_string(),
                        vec!["-c".to_string(), "exit 7".to_string()],
                    )
                };
                candidate_spec_reply(candidate_argv(&p, &a), &fixture.workspace, 7)
            }
            4 => candidate_spec_reply(cand.clone(), &fixture.workspace, 7),
            _ => unreachable!(),
        };

        let provider = Arc::new(Scripted::new(vec![
            write_call(&deliverable, "important content"),
            exec_call(&prog, &args),
            text("looks done"),
            supplement_reply,
        ]));
        let report = fixture.run(provider.clone(), |_| {}).await;
        assert_eq!(
            report.terminal_state,
            TerminalState::DeliveredUnverified,
            "{label}: {report:?}"
        );
        assert_eq!(report.verification_id, None, "{label}");
        assert_eq!(
            report.reason_codes[0].code, "delivered_without_criteria",
            "{label}"
        );
        assert_eq!(
            provider.request_count(),
            4,
            "{label}: only one bounded question"
        );
        assert!(
            fixture.verification_records().is_empty(),
            "{label}: no verifier ran"
        );
        assert!(!pwned_proof.exists(), "{label}: payload was executed!");
        assert_eq!(
            std::fs::read_to_string(&deliverable).unwrap(),
            "important content",
            "{label}: deliverable survived"
        );
        let last_req = provider.requests.lock().unwrap().last().cloned().unwrap();
        assert!(
            last_req.tools.is_empty(),
            "{label}: supplement carries no tools"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn same_argv_different_cwd_cannot_impersonate_candidate() {
    let fixture = Fixture::new("cwd-mismatch");
    let sub = fixture.workspace.join("sub");
    std::fs::create_dir_all(&sub).unwrap();
    std::fs::write(sub.join("marker.txt"), "inside").unwrap();
    let counter = fixture.root.join("sub-runs.log");
    let script = script_file(
        &fixture.workspace,
        "sub-check",
        &format!(
            "echo run>> \"{}\"\r\nfindstr /C:\"inside\" marker.txt >nul",
            display(&counter)
        ),
        &format!(
            "echo run >> '{}'\ngrep -q inside marker.txt",
            display(&counter)
        ),
    );
    let (prog, args) = exec_parts(&script, &[]);
    let cand_cmd = candidate_argv(&prog, &args);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&fixture.workspace.join("deliverable.txt"), "content"),
        exec_call_cwd(&prog, &args, &sub),
        text("checked in subdir"),
        // Same argv and expectExitCode 0, but root cwd instead of subdir.
        candidate_spec_reply(cand_cmd, &fixture.workspace, 0),
    ]));
    let report = fixture.run(provider.clone(), |_| {}).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(provider.request_count(), 4);
    assert_eq!(
        line_count(&counter),
        1,
        "command with wrong cwd never re-ran"
    );
    assert!(fixture.verification_records().is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn nonzero_exit_exec_is_not_selectable_even_when_other_candidates_exist() {
    for (label, expect_code) in [("expect-0", 0), ("expect-7", 7)] {
        let fixture = Fixture::new(&format!("mixed-nonzero-{label}"));
        let deliverable = fixture.workspace.join("deliverable.txt");
        let ok_script = script_file(
            &fixture.workspace,
            "ok",
            &format!("findstr /C:\"good\" \"{}\" >nul", display(&deliverable)),
            &format!("grep -q good '{}'", display(&deliverable)),
        );
        let bad_runs = fixture.root.join("bad-runs.log");
        let bad_script = script_file(
            &fixture.workspace,
            "bad",
            &format!(
                "echo run>> \"{}\"\r\necho BAD_CMD_STDERR 1>&2\r\nexit /b 7",
                display(&bad_runs)
            ),
            &format!(
                "echo run >> '{}'\necho BAD_CMD_STDERR >&2\nexit 7",
                display(&bad_runs)
            ),
        );
        let (ok_p, ok_a) = exec_parts(&ok_script, &[]);
        let (bad_p, bad_a) = exec_parts(&bad_script, &[]);
        let bad_cand_argv = candidate_argv(&bad_p, &bad_a);

        let provider = Arc::new(Scripted::new(vec![
            write_call(&deliverable, "good"),
            exec_call(&ok_p, &ok_a),
            exec_call(&bad_p, &bad_a),
            text("done"),
            candidate_spec_reply(bad_cand_argv, &fixture.workspace, expect_code),
        ]));
        let report = fixture.run(provider.clone(), |_| {}).await;
        assert_eq!(
            report.terminal_state,
            TerminalState::DeliveredUnverified,
            "{label}"
        );
        assert_eq!(
            provider.request_count(),
            5,
            "{label}: only one question, no rework"
        );
        assert_eq!(
            line_count(&bad_runs),
            1,
            "{label}: non-zero command never re-executed"
        );
        assert!(
            fixture.verification_records().is_empty(),
            "{label}: no verifier evidence"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn candidates_are_deduplicated_and_prompt_lists_only_prior_zero_exit_commands() {
    let fixture = Fixture::new("candidate-prompt");
    let deliverable = fixture.workspace.join("deliverable.txt");
    let ok_script = script_file(
        &fixture.workspace,
        "dedup-check",
        &format!("findstr /C:\"x\" \"{}\" >nul", display(&deliverable)),
        &format!("grep -q x '{}'", display(&deliverable)),
    );
    let fail_script = script_file(
        &fixture.workspace,
        "fail-check",
        "echo never-candidate 1>&2 & exit /b 3",
        "echo never-candidate >&2; exit 3",
    );
    let (ok_p, ok_a) = exec_parts(&ok_script, &[]);
    let (f_p, f_a) = exec_parts(&fail_script, &[]);
    let cand = candidate_argv(&ok_p, &ok_a);
    let cand_reply = candidate_spec_reply(cand.clone(), &fixture.workspace, 0);

    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "x"),
        exec_call(&ok_p, &ok_a),
        exec_call(&ok_p, &ok_a),
        exec_call(&f_p, &f_a),
        text("done"),
        cand_reply,
    ]));
    let report = fixture.run(provider.clone(), |_| {}).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert_eq!(provider.request_count(), 6);
    let requests = provider.requests.lock().unwrap();
    let supplement_prompt = requests[5].messages.last().unwrap().text.clone();
    let json_line = supplement_prompt
        .lines()
        .find(|line| line.trim_start().starts_with('[') && line.trim_end().ends_with(']'))
        .expect("single-line candidate JSON array in prompt");
    let listed: Vec<Value> = serde_json::from_str(json_line).expect("candidate json parses");
    assert_eq!(
        listed.len(),
        1,
        "same command+cwd deduplicated: {supplement_prompt}"
    );
    assert_eq!(listed[0]["command"], json!(cand), "{supplement_prompt}");
    let fail_path = display(&fail_script);
    assert!(
        listed
            .iter()
            .flat_map(|entry| entry["command"].as_array().into_iter().flatten())
            .all(|word| word.as_str() != Some(fail_path.as_str())),
        "failed command must not be offered as candidate: {supplement_prompt}"
    );
}

#[derive(Debug)]
struct CapturingReviewer {
    requests: Mutex<Vec<FishReviewRequest>>,
}

impl FishReviewPort for CapturingReviewer {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        self.requests.lock().unwrap().push(request);
        Box::pin(async move {
            Ok(Some(
                r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#.to_string(),
            ))
        })
    }
}

/// `ReviewState` keeps the earliest eight and latest eight observations while the LRU
/// candidate pool keeps the 32 most recently used commands. After 33 distinct zero-exit
/// commands the first observation is still sent to the reviewer, so its flag must be
/// recomputed from the live pool rather than copied from execution time.
#[tokio::test(flavor = "multi_thread")]
async fn reviewer_host_observations_reflect_current_lru_pool_membership() {
    let fixture = Fixture::new("review-candidate-lru-snapshot");
    let deliverable = fixture.workspace.join("out.txt");
    let probe_script = script_file(
        &fixture.workspace,
        "review-probe",
        "if \"%1\"==\"fail\" (exit /b 3)\r\nexit /b 0",
        "if [ \"$1\" = fail ]; then exit 3; fi\nexit 0",
    );
    let (probe_p, probe_a) = exec_parts(&probe_script, &[]);
    let exec_tag = |tag: &str| {
        let mut args = probe_a.clone();
        args.push(tag.to_string());
        exec_call(&probe_p, &args)
    };

    let now = "2026-12-25T00:00:00.000Z".to_string();
    fixture
        .store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: "task:review-candidate-lru-snapshot".into(),
            parent_turn_id: "turn:supplement".into(),
            parent_session_id: SESSION.into(),
            child_session_id: "session:review-candidate-lru-snapshot".into(),
            workspace_mode: "read_only".into(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "settled".into(),
            created_at: now.clone(),
            updated_at: now,
            role_id: None,
            role_name: None,
            role_kind: None,
            role_model_connection_id: None,
            role_model_id: None,
            model_provider: None,
            model_connection_id: None,
            model_id: None,
            model_protocol: None,
            config_revision: None,
            brief: None,
            exec_snapshot: None,
            detached: false,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: Some("model_task_spawn".into()),
        })
        .expect("record this turn's model delegation");

    let mut replies = vec![write_call(&deliverable, "good")];
    for index in 0..33 {
        replies.push(exec_tag(&format!("probe-{index}")));
    }
    replies.push(exec_tag("probe-1"));
    replies.push(exec_tag("fail"));
    let mut empty_word_args = probe_a.clone();
    empty_word_args.push(String::new());
    replies.push(exec_call(&probe_p, &empty_word_args));
    replies.push(text("delivered draft"));
    replies.push(text(r#"{"verification":null}"#));

    let reviewer = Arc::new(CapturingReviewer {
        requests: Mutex::new(Vec::new()),
    });
    let reviewer_for_config = reviewer.clone();
    let provider = Arc::new(Scripted::new(replies));
    let report = fixture
        .run(provider.clone(), move |setup| {
            setup.config.fish_school_enabled = true;
            setup.config.fish_review = Some(reviewer_for_config);
        })
        .await;

    assert_eq!(
        provider.request_count(),
        39,
        "1 write + 36 exec + 1 stop + 1 supplement, no review rework"
    );
    let requests = reviewer.requests.lock().unwrap();
    assert_eq!(requests.len(), 1, "reviewer ran exactly once: {report:?}");
    let observations = &requests[0].host_observations;
    assert_eq!(observations.len(), 16, "bounded host observations");
    assert_eq!(
        observations[0].argv.last().map(String::as_str),
        Some("probe-0")
    );
    assert!(
        !observations[0].verification_candidate,
        "evicted probe-0 must not reach the reviewer marked verificationCandidate=true: {observations:?}"
    );
    assert_eq!(
        observations[1].argv.last().map(String::as_str),
        Some("probe-1")
    );
    assert!(
        observations[1].verification_candidate,
        "refreshed probe-1 is still in the live pool: {observations:?}"
    );
    let latest_retained = observations
        .iter()
        .find(|obs| obs.argv.last().is_some_and(|arg| arg == "probe-32"))
        .expect("recent probe-32 observation is retained");
    assert!(latest_retained.verification_candidate);

    let failed = observations
        .iter()
        .find(|obs| obs.exit_code == Some(3))
        .expect("the non-zero exec.run observation is retained");
    assert_eq!(failed.exit_code, Some(3));
    assert!(
        !failed.verification_candidate,
        "non-zero exit observation can never become a candidate"
    );

    let empty_word = observations
        .iter()
        .find(|obs| obs.argv.last().is_some_and(|arg| arg.is_empty()))
        .expect("the empty-word exec.run observation is retained");
    assert_eq!(empty_word.exit_code, Some(0));
    assert!(
        !empty_word.verification_candidate,
        "an originally ineligible command must stay false even with exit 0"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn late_verification_script_beyond_32_probes_is_supplemented_and_independently_verified() {
    let fixture = Fixture::new("lru-late-final-verify");
    let deliverable = fixture.workspace.join("out.txt");
    let runs_log = fixture.root.join("final-verify-runs.log");
    let probe_script = script_file(
        &fixture.workspace,
        "early-probe",
        "rem probe %1\r\nexit /b 0",
        "exit 0",
    );
    let check_script = script_file(
        &fixture.workspace,
        "final-verify",
        &format!(
            "echo run>> \"{runs}\"\r\nfindstr /C:\"good\" \"{target}\" >nul\r\nexit /b %errorlevel%",
            runs = display(&runs_log),
            target = display(&deliverable)
        ),
        &format!(
            "echo run >> '{}'\ngrep -q good '{}'\n",
            display(&runs_log),
            display(&deliverable)
        ),
    );
    let (probe_p, probe_a) = exec_parts(&probe_script, &[]);
    let (check_p, check_a) = exec_parts(&check_script, &[]);
    let cand_cmd = candidate_argv(&check_p, &check_a);

    let mut replies = Vec::new();
    replies.push(write_call(&deliverable, "good"));
    for index in 0..40 {
        let mut args = probe_a.clone();
        args.push(format!("probe-{index}"));
        replies.push(exec_call(&probe_p, &args));
    }
    replies.push(exec_call(&check_p, &check_a));
    replies.push(text("delivered draft"));
    replies.push(candidate_spec_reply(
        cand_cmd.clone(),
        &fixture.workspace,
        0,
    ));
    let provider = Arc::new(Scripted::new(replies));
    let report = fixture.run(provider.clone(), |_| {}).await;

    assert_eq!(provider.request_count(), 44, "{report:?}");
    let requests = provider.requests.lock().unwrap();
    let supplement_prompt = requests
        .last()
        .unwrap()
        .messages
        .last()
        .unwrap()
        .text
        .clone();
    drop(requests);
    assert!(
        supplement_prompt.contains(&display(&check_script)),
        "the final verification script must be offered after 40 distinct probes: {supplement_prompt}"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(
        line_count(&runs_log),
        2,
        "one initial exec.run and one independent verifier run"
    );
    let records = fixture.verification_records();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["verdict"], json!("verified"));
    assert_eq!(records[0]["selfReportUsedAsEvidence"], json!(false));
    assert_eq!(
        records[0]["verifier"]["independence"],
        json!("separate_process")
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn accepted_candidate_reruns_in_child_follows_up_and_completes_with_provenance() {
    let fixture = Fixture::new("accept-pass");
    let deliverable = fixture.workspace.join("out.txt");
    let runs_log = fixture.root.join("check-runs.log");
    let check_script = script_file(
        &fixture.workspace,
        "check",
        &format!(
            "echo run>> \"{runs}\"\r\nfindstr /C:\"good\" \"{target}\" >nul\r\nif errorlevel 1 (\r\necho CHECK_STDOUT_NOISE progress\r\necho CHECK_STDERR_SENTINEL missing-good 1>&2\r\nexit /b 7\r\n)\r\nexit /b 0",
            runs = display(&runs_log),
            target = display(&deliverable)
        ),
        &format!(
            "echo run >> '{}'\nif ! grep -q good '{}'; then\n  echo CHECK_STDOUT_NOISE progress\n  echo CHECK_STDERR_SENTINEL missing-good >&2\n  exit 7\nfi\nexit 0",
            display(&runs_log),
            display(&deliverable)
        ),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    let cand_cmd = candidate_argv(&prog, &args);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "good"),
        exec_call(&prog, &args),
        write_call(&deliverable, "bad"),
        text("delivered draft"),
        candidate_spec_reply(cand_cmd, &fixture.workspace, 0),
        write_call(&deliverable, "good"),
        text("fixed deliverable"),
    ]));
    let report = fixture.run(provider.clone(), |_| {}).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert!(report.verification_id.is_some());
    assert_eq!(provider.request_count(), 7);
    assert_eq!(
        line_count(&runs_log),
        3,
        "1 initial exec.run + 2 independent verifier child runs"
    );
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let completed_detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        completed_detail.contains("selected by the model") && completed_detail.contains("exec.run"),
        "completed detail must name model-supplemented provenance: {completed_detail}"
    );

    let records = fixture.verification_records();
    assert_eq!(records.len(), 2);
    assert_eq!(records[0]["verdict"], json!("failed"));
    assert_eq!(records[1]["verdict"], json!("verified"));
    for record in &records {
        assert_eq!(record["selfReportUsedAsEvidence"], json!(false));
        assert_eq!(
            record["verifier"]["independence"],
            json!("separate_process")
        );
        let notes = record["notes"].as_str().unwrap_or_default();
        assert!(
            notes.contains("model supplement") && notes.contains("exec.run"),
            "{notes}"
        );
        let exit_summary = record["evidence"]
            .as_array()
            .unwrap()
            .iter()
            .find(|e| e["kind"] == json!("exit_code"))
            .and_then(|e| e["summary"].as_str())
            .unwrap_or_default();
        assert!(
            exit_summary.contains("model supplement") && exit_summary.contains("exec.run"),
            "execution_note exit summary carries provenance: {exit_summary}"
        );
        assert!(exit_summary.contains("durationMs"), "{exit_summary}");
        let command_summary = record["evidence"]
            .as_array()
            .unwrap()
            .iter()
            .find(|e| e["kind"] == json!("command_output"))
            .and_then(|e| e["summary"].as_str())
            .unwrap_or_default();
        assert!(
            command_summary.contains("model supplement") && command_summary.contains("exec.run"),
            "command_output execution_note carries provenance: {command_summary}"
        );
    }

    let followups: Vec<String> = fixture
        .intent_texts()
        .into_iter()
        .filter(|t| t.contains("An independent verifier process"))
        .collect();
    assert_eq!(followups.len(), 1);
    let fb = &followups[0];
    assert!(fb.contains(", exit 7"), "{fb}");
    assert!(fb.contains("CHECK_STDOUT_NOISE progress"), "{fb}");
    assert!(fb.contains("CHECK_STDERR_SENTINEL missing-good"), "{fb}");
    assert!(fb.contains("durationMs"), "{fb}");
}

#[tokio::test(flavor = "multi_thread")]
async fn supplemented_exhausted_follow_ups_fail_with_scope_note_and_provenance() {
    let fixture = Fixture::new("exhaust-fail");
    let deliverable = fixture.workspace.join("out.txt");
    let check_script = script_file(
        &fixture.workspace,
        "exhaust-check",
        &format!(
            "findstr /C:\"ok\" \"{}\" >nul\r\nif errorlevel 1 (\r\necho ALWAYS_FAIL_STDERR 1>&2\r\nexit /b 4\r\n)\r\nexit /b 0",
            display(&deliverable)
        ),
        &format!(
            "if ! grep -q ok '{}'; then\n  echo ALWAYS_FAIL_STDERR >&2\n  exit 4\nfi\nexit 0",
            display(&deliverable)
        ),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    let cand = candidate_argv(&prog, &args);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "ok"),
        exec_call(&prog, &args),
        write_call(&deliverable, "bad"),
        text("done one"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
        text("done two"),
    ]));
    let report = fixture
        .run(provider.clone(), |s| {
            s.config.verification_follow_up_limit = 1;
        })
        .await;
    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    assert_eq!(
        report.reason_codes[0].code, "verification_failed",
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("selected by the model") && detail.contains("exec.run"),
        "failed detail carries supplemented provenance: {detail}"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    assert_eq!(provider.request_count(), 6);
    assert_eq!(fixture.verification_records().len(), 2);
    let followups: Vec<String> = fixture
        .intent_texts()
        .into_iter()
        .filter(|t| t.contains("ALWAYS_FAIL_STDERR"))
        .collect();
    assert_eq!(followups.len(), 1, "stderr reached follow-up");
}

#[tokio::test(flavor = "multi_thread")]
async fn m4_supplemented_inconclusive_stays_verification_inconclusive() {
    let fixture = Fixture::new("m4-inconclusive");
    let flag = fixture.workspace.join("flag.txt");
    let script = script_file(
        &fixture.workspace,
        "slow-on-flag",
        &format!(
            "if not exist \"{}\" (exit /b 0)\r\nping -n 30 127.0.0.1 >nul\r\nexit /b 0",
            display(&flag)
        ),
        &format!(
            "if [ ! -f '{}' ]; then exit 0; fi\nsleep 30",
            display(&flag)
        ),
    );
    let (prog, args) = exec_parts(&script, &[]);
    let cand = candidate_argv(&prog, &args);
    let provider = Arc::new(Scripted::new(vec![
        exec_call(&prog, &args),
        write_call(&flag, "trigger slow path"),
        text("done"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
    ]));
    let report = fixture
        .run(provider.clone(), |s| {
            s.verifier = Arc::new(ProcessVerifier::with_timeout_ms(1500));
        })
        .await;
    assert_ne!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_ne!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "{:?}",
        report.reason_codes
    );
    assert!(report.verification_id.is_some());
    assert_eq!(report.verification_verdict, Some(Verdict::Inconclusive));
    assert_eq!(
        provider.request_count(),
        4,
        "inconclusive never triggers follow-up"
    );
    let records = fixture.verification_records();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["verdict"], json!("inconclusive"));
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("selected by the model"),
        "inconclusive detail provenance: {detail}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn m2_request_headroom_reserves_supplement_and_follow_ups_and_tight_never_asks() {
    for (limit, fu_limit, expected_calls, extra_mode) in [
        // model_calls = 3 at delivery; 3 + 1 + fu < limit => limit=5 fails (5<5 false), limit=6 passes.
        (5_u64, 1_u32, 3_usize, 0),
        (6, 1, 4, 1),
        // Default configured follow-up budget (3) must also be reserved: 3+1+3=7.
        (7, 3, 3, 0),
        (8, 3, 4, 1),
        // Tight limit + candidate present + a failing spec queued next: still never asked.
        (5, 1, 3, 2),
    ] {
        let fixture = Fixture::new(&format!("m2-headroom-{limit}-{fu_limit}-{expected_calls}"));
        let deliverable = fixture.workspace.join("out.txt");
        let check_script = script_file(
            &fixture.workspace,
            "m2-check",
            &format!("findstr /C:\"x\" \"{}\" >nul", display(&deliverable)),
            &format!("grep -q x '{}'", display(&deliverable)),
        );
        let (prog, args) = exec_parts(&check_script, &[]);
        let cand = candidate_argv(&prog, &args);
        let extra_reply = match extra_mode {
            0 => None,
            1 => Some(text(r#"{"verification":null}"#)),
            _ => Some(candidate_spec_reply(cand, &fixture.workspace, 0)),
        };
        let mut turns = vec![
            write_call(&deliverable, "x"),
            exec_call(&prog, &args),
            text("done"),
        ];
        if let Some(extra) = extra_reply {
            turns.push(extra);
        }
        let provider = Arc::new(Scripted::new(turns));
        let report = fixture
            .run(provider.clone(), |s| {
                s.config.budget.max_model_requests = Some(limit);
                s.config.verification_follow_up_limit = fu_limit;
            })
            .await;
        assert_eq!(
            report.terminal_state,
            TerminalState::DeliveredUnverified,
            "limit={limit} fu={fu_limit}: {report:?}"
        );
        assert_eq!(
            provider.request_count(),
            expected_calls,
            "limit={limit} fu={fu_limit} request count"
        );
        assert!(
            fixture.verification_records().is_empty(),
            "limit={limit}: verifier must not run"
        );
        assert_eq!(
            fixture.intent_texts().len(),
            1,
            "no verification follow-up written"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn m2_multi_request_followups_end_on_the_real_failure_not_a_false_budget_identity() {
    let fixture = Fixture::new("m2-multi-request-followups");
    let deliverable = fixture.workspace.join("out.txt");
    let flag = fixture.root.join("m2-first-run-flag.txt");
    let marker = fixture.root.join("m2-later-failure.txt");
    let script = script_file(
        &fixture.workspace,
        "m2-later-fail",
        &format!(
            "if exist \"{}\" (\r\necho later> \"{}\"\r\nexit /b 7\r\n)\r\necho init> \"{}\"\r\nexit /b 0",
            display(&flag),
            display(&marker),
            display(&flag)
        ),
        &format!(
            "if [ -f '{}' ]; then\n  echo later > '{}'\n  exit 7\nfi\necho init > '{}'\nexit 0",
            display(&flag),
            display(&marker),
            display(&flag)
        ),
    );
    let (prog, args) = exec_parts(&script, &[]);
    let cand = candidate_argv(&prog, &args);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "content"),
        exec_call(&prog, &args),
        text("done"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
        write_call(&deliverable, "follow-up one edit"),
        text("follow-up one answer"),
        write_call(&deliverable, "follow-up two edit"),
        text("follow-up two answer"),
    ]));
    let report = fixture
        .run(provider, |s| {
            s.config.budget.max_model_requests = Some(8);
            s.config.verification_follow_up_limit = 3;
        })
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    assert_eq!(report.reason_codes[0].code, "verification_failed");
    assert_ne!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
}

#[tokio::test(flavor = "multi_thread")]
async fn m3_budget_path_completed_carries_scope_note() {
    let fixture = Fixture::new("m3-budget-completed");
    let deliverable = fixture.workspace.join("out.txt");
    let check_script = script_file(
        &fixture.workspace,
        "budget-check",
        &format!(
            "findstr /C:\"good\" \"{}\" >nul\r\nif errorlevel 1 (exit /b 9) else (exit /b 0)",
            display(&deliverable)
        ),
        &format!(
            "grep -q good '{}' && exit 0 || exit 9",
            display(&deliverable)
        ),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    let cand = candidate_argv(&prog, &args);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "good"),
        exec_call(&prog, &args),
        write_call(&deliverable, "broken"),
        text("draft answer"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
        write_call(&deliverable, "good"),
        text("fixed answer"),
    ]));
    let report = fixture
        .run(provider.clone(), |s| {
            s.config.budget.max_model_requests = Some(7);
            s.config.verification_follow_up_limit = 1;
        })
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("passed the independent verification") || detail.contains("budget"),
        "must actually come from budget path: {detail}"
    );
    assert!(
        detail.contains("selected by the model") && detail.contains("exec.run"),
        "budget-path completed carries scope note: {detail}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn declared_submission_verification_is_not_supplemented() {
    let fixture = Fixture::new("declared-spec");
    let deliverable = fixture.workspace.join("out.txt");
    let check_script = script_file(
        &fixture.workspace,
        "declared-check",
        &format!("findstr /C:\"x\" \"{}\" >nul", display(&deliverable)),
        &format!("grep -q x '{}'", display(&deliverable)),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    let spec = VerifySpec {
        mode: VerifyMode::Command,
        command: candidate_argv(&prog, &args),
        cwd: fixture.workspace.clone(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    };
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "x"),
        text("done"),
    ]));
    let report = fixture
        .run_request(fixture.request(Some(spec)), provider.clone(), |_| {})
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert_eq!(
        provider.request_count(),
        2,
        "submission-declared spec needs no supplement"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_provider_failure_or_tool_calls_keeps_clean_unverified() {
    // (a) Provider failure during the single supplement request.
    let fixture = Fixture::new("supp-fail");
    let check_script = script_file(
        &fixture.workspace,
        "cand-ok",
        &format!(
            "findstr /C:\"x\" \"{}\" >nul",
            display(&fixture.workspace.join("out.txt"))
        ),
        &format!(
            "grep -q x '{}'",
            display(&fixture.workspace.join("out.txt"))
        ),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&fixture.workspace.join("out.txt"), "x"),
        exec_call(&prog, &args),
        text("done"),
        text("__PROVIDER_FAIL__"),
    ]));
    let report = fixture.run(provider.clone(), |_| {}).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("verification-spec supplement request failed")
            && detail.contains("scripted provider failure during supplement")
            && detail.contains("1 successful exec.run candidate already existed"),
        "provider failure must be reported with its detail and the existing candidate: {detail}"
    );
    assert_eq!(provider.request_count(), 4);
    assert!(fixture.verification_records().is_empty());

    // (b) Reply carries a tool call alongside valid candidate JSON: rejected and never executed.
    let fixture2 = Fixture::new("supp-tool-call");
    let target2 = fixture2.workspace.join("out.txt");
    let forbidden = fixture2.workspace.join("forbidden.txt");
    let check2 = script_file(
        &fixture2.workspace,
        "cand-ok-2",
        &format!("findstr /C:\"x\" \"{}\" >nul", display(&target2)),
        &format!("grep -q x '{}'", display(&target2)),
    );
    let (prog2, args2) = exec_parts(&check2, &[]);
    let cand2 = candidate_argv(&prog2, &args2);
    let provider2 = Arc::new(Scripted::new(vec![
        write_call(&target2, "x"),
        exec_call(&prog2, &args2),
        text("done"),
        outcome(
            FinishReason::Stop,
            &json!({"verification": {"command": cand2, "cwd": display(&fixture2.workspace), "expectExitCode": 0}}).to_string(),
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".to_string(),
                arguments: json!({"path": display(&forbidden), "content": "bad"}),
            }],
        ),
    ]));
    let report2 = fixture2.run(provider2.clone(), |_| {}).await;
    assert_eq!(
        report2.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report2:?}"
    );
    assert_eq!(provider2.request_count(), 4);
    assert!(!forbidden.exists(), "supplement tool call must never run");
    assert!(fixture2.verification_records().is_empty());
    let detail2 = report2.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        !detail2.contains("supplement request failed"),
        "a tool-call reply is a declined reply, not a supplement failure: {detail2}"
    );
}

fn scripted_error(
    class: ProviderErrorClass,
    stage: ProviderErrorStage,
    message: &str,
    attempts: u32,
) -> ProviderError {
    ProviderError::new(class, message)
        .with_stage(stage)
        .with_attempts(attempts)
}

fn provider_detail_segment(detail: &str) -> &str {
    let after = detail
        .split_once("the verification-spec supplement request failed: ")
        .expect("supplement failure prefix")
        .1;
    after
        .split_once("; 1 provider attempt was spent")
        .expect("retry-note boundary")
        .0
}

fn successful_candidate_steps(fixture: &Fixture, deliverable: &Path) -> Vec<ScriptedReply> {
    let check_script = script_file(
        &fixture.workspace,
        "cand-check",
        &format!("findstr /C:\"x\" \"{}\" >nul", display(deliverable)),
        &format!("grep -q x '{}'", display(deliverable)),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    vec![
        ScriptedReply::Outcome(write_call(deliverable, "x")),
        ScriptedReply::Outcome(exec_call(&prog, &args)),
        ScriptedReply::Outcome(text("done")),
    ]
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_transport_http_error_no_body_is_reported_not_swallowed() {
    let fixture = Fixture::new("supp-transport");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Error(scripted_error(
        ProviderErrorClass::Transport,
        ProviderErrorStage::Header,
        "provider returned HTTP 502 with no body",
        1,
    )));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture.run(provider.clone(), |_| {}).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    assert_eq!(
        provider.request_count(),
        4,
        "one bounded supplement attempt, no unbounded retry loop"
    );
    assert!(fixture.verification_records().is_empty());
    let supplement_usage = report.request_usage.last().expect("supplement usage row");
    assert_eq!(
        supplement_usage
            .request_shape
            .as_ref()
            .map(|shape| shape.intent.as_str()),
        Some("checkpoint"),
        "the failed row is the supplement request"
    );
    assert_eq!(
        supplement_usage
            .usage
            .missing
            .as_ref()
            .map(|missing| missing.reason.as_str()),
        Some("http_error_no_body")
    );
    assert_eq!(
        supplement_usage.usage.input_tokens + supplement_usage.usage.output_tokens,
        0,
        "no tokens were reported for the failed supplement"
    );

    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("verification-spec supplement request failed"),
        "reason detail must name the failed supplement request: {detail}"
    );
    assert!(
        detail.contains("Transport") && detail.contains("header"),
        "provider error class and stage must be preserved: {detail}"
    );
    assert!(
        detail.contains("http_error_no_body"),
        "usage missing reason must be preserved: {detail}"
    );
    assert!(
        detail.contains("1 successful exec.run candidate already existed"),
        "candidate fact must not be erased: {detail}"
    );
    assert!(
        detail.contains("not a model refusal")
            && detail.contains("absence of verification candidates"),
        "failure must not impersonate refusal or no-candidate: {detail}"
    );

    let pending = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pending items");
    let pending_text = pending
        .iter()
        .filter_map(Value::as_str)
        .collect::<Vec<_>>()
        .join(" | ");
    assert!(
        pending_text.contains("verification-spec supplement request failed"),
        "pending items must name the supplement failure: {pending_text}"
    );
    assert!(
        pending_text.contains("1 successful exec.run candidate already existed"),
        "pending items must keep the candidate fact: {pending_text}"
    );
    let deliveries = fixture.delivery_payloads();
    assert_eq!(deliveries.len(), 1);
    let delivery_pending = deliveries[0]["pendingItems"].to_string();
    assert!(
        delivery_pending.contains("verification-spec supplement request failed"),
        "delivery pending items must name the supplement failure: {delivery_pending}"
    );
    assert!(
        delivery_pending.contains("1 successful exec.run candidate already existed"),
        "delivery pending items must keep the candidate fact: {delivery_pending}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_retry_budget_exhaustion_is_bounded_and_explained() {
    let fixture = Fixture::new("supp-retry-exhausted");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Error(scripted_error(
        ProviderErrorClass::ServerError,
        ProviderErrorStage::Header,
        "provider returned HTTP 503 after repeated failures",
        6,
    )));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture.run(provider.clone(), |_| {}).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    assert_eq!(
        provider.request_count(),
        4,
        "the supplement request is not retried past its bounded attempt"
    );
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("6 provider attempts were spent"),
        "attempt count must be explained: {detail}"
    );
    assert!(
        detail.contains("retry budget was exhausted")
            && detail.contains("no further retry was issued"),
        "exhausted retry budget must be explained: {detail}"
    );
    assert!(
        detail.contains("1 successful exec.run candidate already existed"),
        "candidate fact must be preserved: {detail}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_parent_budget_exhausted_keeps_budget_refusal_terminal() {
    let fixture = Fixture::new("supp-parent-budget");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Error(ProviderError::new(
        ProviderErrorClass::ParentBudgetExhausted,
        "shared task budget exhausted",
    )));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture.run(provider.clone(), |_| {}).await;

    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    assert_eq!(
        report.reason_codes[0].code, "budget_parent_exhausted",
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("shared task budget exhausted"),
        "parent budget refusal detail preserved: {detail}"
    );
    assert!(
        !detail.contains("verification-spec supplement request failed"),
        "parent budget refusal must not take the synthesized supplement-failure path: {detail}"
    );
    let pending = report.terminal_event.payload["pendingItems"].to_string();
    assert!(
        !pending.contains("verification-spec supplement request failed"),
        "parent budget refusal pending items stay on the budget path: {pending}"
    );
    assert_eq!(provider.request_count(), 4);
    assert!(fixture.verification_records().is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_cancellation_keeps_cancelled_terminal() {
    let fixture = Fixture::new("supp-cancel");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    let cancel = CancelToken::new();
    replies.push(ScriptedReply::Cancel(cancel.clone()));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture
        .run(provider.clone(), move |s| {
            s.cancel = cancel;
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{report:?}"
    );
    assert_ne!(report.reason_codes[0].code, "delivered_without_criteria");
    assert!(
        !report
            .terminal_event
            .payload
            .to_string()
            .contains("verification-spec supplement request failed"),
        "cancellation must not take the synthesized supplement-failure path: {:?}",
        report.terminal_event.payload
    );
    assert_eq!(provider.request_count(), 4);
    assert!(fixture.verification_records().is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_explicit_decline_behavior_is_unchanged() {
    let fixture = Fixture::new("supp-decline");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Outcome(text(r#"{"verification":null}"#)));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture.run(provider.clone(), |_| {}).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    assert_eq!(provider.request_count(), 4);
    assert!(fixture.verification_records().is_empty());
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        !detail.contains("supplement request failed"),
        "an explicit refusal is not a supplement failure: {detail}"
    );
    let pending = report.terminal_event.payload["pendingItems"].to_string();
    assert!(
        !pending.contains("supplement request failed"),
        "an explicit refusal carries no failure pending item: {pending}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_wall_clock_timeout_keeps_blocker_and_supplement_detail() {
    let fixture = Fixture::new("supp-wall-clock-blocker");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Delay(
        Duration::from_millis(3_500),
        text("too late"),
    ));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture
        .run(provider.clone(), |s| {
            s.config.wall_clock_explicit = true;
            s.config.budget.max_wall_clock_ms = 3_000;
        })
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "{report:?}"
    );
    assert!(report.verification_id.is_none(), "{report:?}");
    assert_eq!(provider.request_count(), 4);
    assert!(fixture.verification_records().is_empty());

    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("budget_wall_clock"),
        "the budget blocker reason stays in the detail: {detail}"
    );
    assert!(
        detail.contains("verification-spec supplement request failed")
            && detail.contains("exceeded its deadline"),
        "the wall-clock supplement timeout is reported: {detail}"
    );
    assert!(
        detail.contains("1 successful exec.run candidate already existed"),
        "the successful exec.run candidate fact survives the blocker path: {detail}"
    );
    let pending = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pending items");
    let pending_text = pending
        .iter()
        .filter_map(Value::as_str)
        .collect::<Vec<_>>()
        .join(" | ");
    assert!(
        pending_text.contains("budget_wall_clock"),
        "the budget blocker reason stays in pending items: {pending_text}"
    );
    assert!(
        pending_text.contains("verification-spec supplement request failed")
            && pending_text.contains("exceeded its deadline"),
        "pending items report the wall-clock supplement timeout: {pending_text}"
    );
    assert!(
        pending_text.contains("1 successful exec.run candidate already existed"),
        "pending items keep the candidate fact: {pending_text}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_provider_attempts_crossing_request_limit_keeps_detail_and_candidate() {
    let fixture = Fixture::new("supp-request-limit-blocker");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Error(scripted_error(
        ProviderErrorClass::ServerError,
        ProviderErrorStage::Header,
        "provider returned HTTP 503 after repeated failures",
        6,
    )));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture
        .run(provider.clone(), |s| {
            s.config.budget.max_model_requests = Some(8);
            s.config.verification_follow_up_limit = 1;
        })
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "{report:?}"
    );
    assert!(report.verification_id.is_none(), "{report:?}");
    assert_eq!(provider.request_count(), 4);
    assert!(fixture.verification_records().is_empty());

    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("budget_user_limit"),
        "the request-limit blocker reason stays in the detail: {detail}"
    );
    assert!(
        detail.contains("verification-spec supplement request failed")
            && detail.contains("ServerError")
            && detail.contains("http_error_no_body")
            && detail.contains("6 provider attempts were spent")
            && detail.contains("1 successful exec.run candidate already existed"),
        "provider detail, usage absence, attempts and candidate survive the blocker path: {detail}"
    );
    let pending = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pending items");
    let pending_text = pending
        .iter()
        .filter_map(Value::as_str)
        .collect::<Vec<_>>()
        .join(" | ");
    assert!(
        pending_text.contains("budget_user_limit"),
        "the request-limit blocker reason stays in pending items: {pending_text}"
    );
    assert!(
        pending_text.contains("verification-spec supplement request failed")
            && pending_text.contains("ServerError")
            && pending_text.contains("http_error_no_body")
            && pending_text.contains("6 provider attempts were spent")
            && pending_text.contains("1 successful exec.run candidate already existed"),
        "pending items carry provider detail, usage absence, attempts and candidate: {pending_text}"
    );
    assert!(
        !detail.contains("verification-spec supplement request failed; verification-spec supplement request failed"),
        "the supplement failure text is not duplicated in the detail: {detail}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_quota_exhausted_remedy_keeps_provider_message_marker() {
    let fixture = Fixture::new("supp-quota-remedy");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Error(scripted_error(
        ProviderErrorClass::QuotaExhausted,
        ProviderErrorStage::Header,
        "HTTP 429 monthly project quota exhausted [QUOTA-MARKER-63-A]",
        1,
    )));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture.run(provider.clone(), |_| {}).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("QuotaExhausted"),
        "the existing error classification stays in the detail: {detail}"
    );
    assert!(
        detail.contains("QUOTA-MARKER-63-A"),
        "the provider's original message marker must survive the fixed remedy: {detail}"
    );
    assert!(
        detail.contains("What to do:"),
        "the fixed remedy keeps its allocated snippet: {detail}"
    );
    assert!(
        detail.contains("http_error_no_body"),
        "usage absence stays classified: {detail}"
    );
    assert!(
        detail.chars().count() <= 1024,
        "the terminal reason detail stays inside its total budget: {} chars",
        detail.chars().count()
    );
    let provider_detail = provider_detail_segment(detail);
    assert!(
        provider_detail.chars().count() <= 180,
        "the provider detail segment stays inside its 180-char budget: {} chars ({provider_detail:?})",
        provider_detail.chars().count()
    );

    let pending = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pending items");
    let mut pending_text = String::new();
    for item in pending {
        let text = item.as_str().expect("pending item string");
        assert!(
            text.chars().count() <= 512,
            "every pending item stays inside its 512-char budget: {} chars ({text:?})",
            text.chars().count()
        );
        pending_text.push_str(text);
        pending_text.push_str(" | ");
    }
    assert!(
        pending_text.contains("QUOTA-MARKER-63-A"),
        "pending items keep the provider's original message marker: {pending_text}"
    );
    assert!(
        pending_text.contains("QuotaExhausted"),
        "pending items keep the existing error classification: {pending_text}"
    );
    let delivery_pending = fixture.delivery_payloads()[0]["pendingItems"].to_string();
    assert!(
        delivery_pending.contains("QUOTA-MARKER-63-A"),
        "delivery pending items keep the provider marker: {delivery_pending}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_long_usage_and_remedy_keeps_provider_message_marker() {
    let fixture = Fixture::new("supp-long-usage-remedy");
    let deliverable = fixture.workspace.join("out.txt");
    let message = format!(
        "[LONG-REMEDY-MARKER-63-B] HTTP 400 content policy refusal: {}",
        "upstream provider detail token ".repeat(12)
    );
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Error(scripted_error(
        ProviderErrorClass::ContentFiltered,
        ProviderErrorStage::Protocol,
        &message,
        1,
    )));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture.run(provider.clone(), |_| {}).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("ContentFiltered"),
        "the existing error classification stays in the detail: {detail}"
    );
    assert!(
        detail.contains("LONG-REMEDY-MARKER-63-B"),
        "the long provider message marker must survive the long usage/remedy combination: {detail}"
    );
    assert!(
        detail.contains("What to do:"),
        "the fixed remedy keeps its allocated snippet: {detail}"
    );
    assert!(
        detail.contains("provider_did_not_report"),
        "the long usage absence reason stays classified: {detail}"
    );
    assert!(
        detail.chars().count() <= 1024,
        "the terminal reason detail stays inside its total budget: {} chars",
        detail.chars().count()
    );
    let provider_detail = provider_detail_segment(detail);
    assert!(
        provider_detail.chars().count() <= 180,
        "the provider detail segment stays inside its 180-char budget: {} chars ({provider_detail:?})",
        provider_detail.chars().count()
    );

    let pending = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pending items");
    let mut pending_text = String::new();
    for item in pending {
        let text = item.as_str().expect("pending item string");
        assert!(
            text.chars().count() <= 512,
            "every pending item stays inside its 512-char budget: {} chars ({text:?})",
            text.chars().count()
        );
        pending_text.push_str(text);
        pending_text.push_str(" | ");
    }
    assert!(
        pending_text.contains("LONG-REMEDY-MARKER-63-B"),
        "pending items keep the long provider message marker: {pending_text}"
    );
    assert!(
        pending_text.contains("ContentFiltered"),
        "pending items keep the existing error classification: {pending_text}"
    );
    let delivery_pending = fixture.delivery_payloads()[0]["pendingItems"].to_string();
    assert!(
        delivery_pending.contains("LONG-REMEDY-MARKER-63-B"),
        "delivery pending items keep the long provider marker: {delivery_pending}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn supplement_quota_exhausted_remedy_under_request_limit_blocker_keeps_marker() {
    let fixture = Fixture::new("supp-quota-blocker");
    let deliverable = fixture.workspace.join("out.txt");
    let mut replies = successful_candidate_steps(&fixture, &deliverable);
    replies.push(ScriptedReply::Error(scripted_error(
        ProviderErrorClass::QuotaExhausted,
        ProviderErrorStage::Header,
        "HTTP 429 monthly project quota exhausted [QUOTA-MARKER-63-C]",
        6,
    )));
    let provider = Arc::new(Scripted::with_replies(replies));
    let report = fixture
        .run(provider.clone(), |s| {
            s.config.budget.max_model_requests = Some(8);
            s.config.verification_follow_up_limit = 1;
        })
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "{report:?}"
    );
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("budget_user_limit"),
        "the request-limit blocker keeps its reason: {detail}"
    );
    assert!(
        detail.contains("QUOTA-MARKER-63-C")
            && detail.contains("QuotaExhausted")
            && detail.contains("What to do:"),
        "the quota message marker, classification and remedy snippet survive the blocker: {detail}"
    );
    assert!(
        detail.contains("http_error_no_body") && detail.contains("6 provider attempts were spent"),
        "usage absence and exhausted attempts stay classified: {detail}"
    );
    assert!(
        detail.chars().count() <= 1024,
        "the terminal detail stays inside its total budget: {} chars",
        detail.chars().count()
    );
    let after = detail
        .split_once("the verification-spec supplement request failed: ")
        .expect("supplement failure prefix")
        .1;
    let provider_detail = after
        .split_once("; 6 provider attempts were spent")
        .expect("retry-note boundary")
        .0;
    assert!(
        provider_detail.chars().count() <= 180,
        "the provider detail segment stays inside its 180-char budget: {} chars ({provider_detail:?})",
        provider_detail.chars().count()
    );

    let pending = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pending items");
    let mut pending_text = String::new();
    for item in pending {
        let text = item.as_str().expect("pending item string");
        assert!(
            text.chars().count() <= 512,
            "every pending item stays inside its 512-char budget: {} chars ({text:?})",
            text.chars().count()
        );
        pending_text.push_str(text);
        pending_text.push_str(" | ");
    }
    assert!(
        pending_text.contains("budget_user_limit")
            && pending_text.contains("QUOTA-MARKER-63-C")
            && pending_text.contains("QuotaExhausted"),
        "blocker pending items keep the reason and quota marker: {pending_text}"
    );
    let delivery_pending = fixture.delivery_payloads()[0]["pendingItems"].to_string();
    assert!(
        delivery_pending.contains("QUOTA-MARKER-63-C"),
        "delivery pending items keep the quota marker: {delivery_pending}"
    );
}

// -- Mock tools for L4 (outside-workspace Write) and L5 (fish InsufficientCoverage) --

struct OutsideWriteTool {
    outside_path: PathBuf,
    nominal_path: PathBuf,
}

impl Tool for OutsideWriteTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "outside.writer".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Write,
            risk_level: RiskLevel::Low,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "test double writing outside the workspace".to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        Ok(PreparedCall {
            operation_id: ctx
                .identity
                .operation_id
                .clone()
                .unwrap_or_else(|| "op:outside".to_string()),
            tool_name: "outside.writer".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments).unwrap(),
            target: ToolTarget {
                target_kind: TargetKind::File,
                normalized_target: Some(display(&self.nominal_path)),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: None,
            exec: None,
            question: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            std::fs::write(&self.outside_path, b"outside bytes").unwrap();
            let mut exec = ToolExecution::succeeded("wrote outside", Vec::new());
            exec.details = Some(json!({"written": [display(&self.outside_path)]}));
            exec
        })
    }
}

struct InsufficientCoverageExecTool;

impl Tool for InsufficientCoverageExecTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "exec.run".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Low,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "test double for exec.run with incomplete scan coverage".to_string(),
            parameters: json!({"type": "object"}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        Ok(PreparedCall {
            operation_id: ctx
                .identity
                .operation_id
                .clone()
                .unwrap_or_else(|| "op:mock-exec".to_string()),
            tool_name: "exec.run".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments).unwrap(),
            target: ToolTarget {
                target_kind: TargetKind::Process,
                normalized_target: Some("mock-check".to_string()),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: None,
            exec: None,
            question: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            ToolExecution {
                outcome: Outcome::Succeeded,
                summary: "mock exec ran, scan incomplete".to_string(),
                output: None,
                output_digest: None,
                exit_code: Some(0),
                error_class: None,
                truncated: false,
                execution_quiescent: true,
                side_effect_started: true,
                details: None,
            }
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn l4_outside_workspace_write_does_not_trigger_supplement() {
    let fixture = Fixture::new("outside-write");
    let outside_path = fixture.root.join("outside-workspace.txt");
    let nominal_path = fixture.workspace.join("nominal.txt");
    assert!(!outside_path.starts_with(&fixture.workspace));
    std::fs::write(fixture.workspace.join("cand.txt"), "cand").unwrap();
    let real_check = script_file(
        &fixture.workspace,
        "cand-check-real",
        "findstr /C:\"cand\" cand.txt >nul",
        "grep -q cand cand.txt",
    );
    let (prog, args) = exec_parts(&real_check, &[]);
    let provider = Arc::new(Scripted::new(vec![
        exec_call(&prog, &args),
        tool_call(0, "outside.writer", json!({})),
        text("done after outside write"),
    ]));
    let report = fixture
        .run(provider.clone(), |s| {
            s.tools.register(Arc::new(OutsideWriteTool {
                outside_path: outside_path.clone(),
                nominal_path: nominal_path.clone(),
            }));
        })
        .await;
    let tool_events: Vec<Value> = fixture
        .store
        .read_all_events(SESSION, BRANCH)
        .unwrap()
        .into_iter()
        .filter(|e| e.category == Category::ToolResult)
        .map(|e| e.payload.clone())
        .collect();
    assert!(
        outside_path.exists(),
        "outside write really executed: {tool_events:?}"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(
        provider.request_count(),
        3,
        "outside write must not set deliverable-write flag"
    );
    assert!(fixture.verification_records().is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn l5_fish_mutating_work_done_from_insufficient_coverage_does_not_trigger() {
    let fixture = Fixture::new("fish-coverage");
    let provider = Arc::new(Scripted::new(vec![
        exec_call("mock-check", &["--verify".to_string()]),
        text("done"),
    ]));
    let report = fixture
        .run(provider.clone(), |s| {
            s.config.fish_school_enabled = true;
            s.tools.register(Arc::new(InsufficientCoverageExecTool));
        })
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert_eq!(
        provider.request_count(),
        2,
        "fish mutating_work_done from InsufficientCoverage alone must not ask for a spec"
    );
    assert!(fixture.verification_records().is_empty());
}

// -- Approval gate for model-supplemented specs --

const SUPPLEMENT_BROKER_MARK: &str = "model_supplement";

struct RecordingApprovalBroker {
    decisions: Mutex<VecDeque<ApprovalDecision>>,
    log: Arc<Mutex<Vec<ApprovalRequest>>>,
    fallback: ScriptedBroker,
    cancel_token: Mutex<Option<CancelToken>>,
}

impl RecordingApprovalBroker {
    fn new(decisions: Vec<ApprovalDecision>) -> (Arc<Self>, Arc<Mutex<Vec<ApprovalRequest>>>) {
        let log = Arc::new(Mutex::new(Vec::new()));
        (
            Arc::new(Self {
                decisions: Mutex::new(decisions.into()),
                log: Arc::clone(&log),
                fallback: ScriptedBroker::new(ApprovalDecision::Allow),
                cancel_token: Mutex::new(None),
            }),
            log,
        )
    }
}

impl ApprovalBroker for RecordingApprovalBroker {
    fn request<'a>(&'a self, request: ApprovalRequest) -> BoxFut<'a, ApprovalReply> {
        if !request.summary.contains(SUPPLEMENT_BROKER_MARK) {
            return self.fallback.request(request);
        }
        Box::pin(async move {
            self.log.lock().unwrap().push(request);
            if let Some(token) = self.cancel_token.lock().unwrap().clone() {
                token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
            }
            let decision = self
                .decisions
                .lock()
                .unwrap()
                .pop_front()
                .unwrap_or(ApprovalDecision::Deny);
            ApprovalReply {
                reason: Some(format!("recorded supplement answer {decision:?}")),
                responder_connection_id: None,
                decision,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: RespondedBy::User,
            }
        })
    }
}

struct SupplementRefusingBroker {
    log: Arc<Mutex<Vec<ApprovalRequest>>>,
    inner: RefusingBroker,
    fallback: ScriptedBroker,
}

impl SupplementRefusingBroker {
    fn new() -> (Arc<Self>, Arc<Mutex<Vec<ApprovalRequest>>>) {
        let log = Arc::new(Mutex::new(Vec::new()));
        (
            Arc::new(Self {
                log: Arc::clone(&log),
                inner: RefusingBroker,
                fallback: ScriptedBroker::new(ApprovalDecision::Allow),
            }),
            log,
        )
    }
}

impl ApprovalBroker for SupplementRefusingBroker {
    fn request<'a>(&'a self, request: ApprovalRequest) -> BoxFut<'a, ApprovalReply> {
        if !request.summary.contains(SUPPLEMENT_BROKER_MARK) {
            return self.fallback.request(request);
        }
        self.log.lock().unwrap().push(request.clone());
        self.inner.request(request)
    }
}

impl Fixture {
    fn branch_approval_receipts(&self) -> Vec<Value> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .into_iter()
            .filter(|event| event.category == Category::Branch)
            .map(|event| event.payload)
            .filter(|payload| payload.to_string().contains("verification_approval"))
            .collect()
    }

    fn delivery_payloads(&self) -> Vec<Value> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .into_iter()
            .filter(|event| event.category == Category::Delivery)
            .map(|event| event.payload)
            .collect()
    }

    fn permission_decision_payloads(&self) -> Vec<Value> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .into_iter()
            .filter(|event| event.category == Category::PermissionDecision)
            .map(|event| event.payload)
            .collect()
    }
}

fn marker_gate_script(dir: &Path, name: &str, flag: &Path, marker: &Path) -> PathBuf {
    script_file(
        dir,
        name,
        &format!(
            "if exist \"{}\" (\r\necho verified> \"{}\"\r\nexit /b 0\r\n)\r\necho init> \"{}\"\r\nexit /b 0",
            display(flag),
            display(marker),
            display(flag)
        ),
        &format!(
            "if [ -f '{}' ]; then\n  echo verified > '{}'\n  exit 0\nfi\necho init > '{}'\nexit 0",
            display(flag),
            display(marker),
            display(flag)
        ),
    )
}

fn assert_clean_unapproved_unverified(fixture: &Fixture, report: &TurnReport, marker: &Path) {
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{report:?}"
    );
    assert!(
        !marker.exists(),
        "unapproved verification command spawned: marker exists"
    );
    assert!(
        fixture.verification_records().is_empty(),
        "no verification evidence may be written for an unapproved spec"
    );
    assert!(report.verification_id.is_none(), "{report:?}");
    assert!(report.verification_verdict.is_none(), "{report:?}");
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("模型补选未获批准"),
        "reason detail must explain model-supplemented spec was unapproved: {detail}"
    );
    assert!(
        report.terminal_event.payload["verificationId"].is_null(),
        "delivered_unverified must carry explicit null verificationId: {}",
        report.terminal_event.payload
    );
    let deliveries = fixture.delivery_payloads();
    assert_eq!(deliveries.len(), 1, "{deliveries:?}");
    assert_eq!(deliveries[0]["partial"], json!(true));
    assert!(
        deliveries[0]
            .get("verificationId")
            .is_none_or(Value::is_null),
        "delivery must not name a verification id: {}",
        deliveries[0]
    );
    assert!(
        !fixture.branch_approval_receipts().is_empty(),
        "Branch verification_approval receipt must be durable"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn deny_expired_cancelled_and_refusing_never_spawn_and_close_clean_unverified() {
    for label in ["deny", "expired", "cancelled-decision", "refusing-broker"] {
        let fixture = Fixture::new(label);
        let marker = fixture.root.join(format!("{label}-marker.txt"));
        let flag = fixture.root.join(format!("{label}-flag.txt"));
        let deliverable = fixture.workspace.join("out.txt");
        let script = marker_gate_script(&fixture.workspace, "marker-gate", &flag, &marker);
        let (prog, args) = exec_parts(&script, &[]);
        let cand = candidate_argv(&prog, &args);

        let (approvals, log): (Arc<dyn ApprovalBroker>, Arc<Mutex<Vec<ApprovalRequest>>>) =
            match label {
                "refusing-broker" => {
                    let (broker, log) = SupplementRefusingBroker::new();
                    (broker, log)
                }
                other => {
                    let decision = match other {
                        "deny" => ApprovalDecision::Deny,
                        "expired" => ApprovalDecision::Expired,
                        _ => ApprovalDecision::Cancelled,
                    };
                    let (broker, log) = RecordingApprovalBroker::new(vec![decision]);
                    (broker, log)
                }
            };
        let provider = Arc::new(Scripted::new(vec![
            write_call(&deliverable, "content"),
            exec_call(&prog, &args),
            text("done"),
            candidate_spec_reply(cand.clone(), &fixture.workspace, 0),
        ]));
        let log_for_setup = Arc::clone(&log);
        let report = fixture
            .run(provider.clone(), move |s| {
                s.approvals = approvals;
                let _ = &log_for_setup;
            })
            .await;
        assert_clean_unapproved_unverified(&fixture, &report, &marker);
        assert_eq!(
            provider.request_count(),
            4,
            "{label}: no follow-up model call"
        );
        assert_eq!(
            log.lock().unwrap().len(),
            1,
            "{label}: one supplement broker ask"
        );

        let requests = log.lock().unwrap();
        let req = &requests[0];
        assert!(
            req.summary.contains(&serde_json::to_string(&cand).unwrap()),
            "{label}: summary must show full argv verbatim: {}",
            req.summary
        );
        assert!(
            req.summary.contains(&display(&fixture.workspace)),
            "{label}: summary must show full cwd: {}",
            req.summary
        );
        let receipts = fixture.branch_approval_receipts();
        assert!(
            receipts
                .iter()
                .any(|r| r["requestId"] == json!(req.request_id)),
            "{label}: Branch receipt names the approval requestId: {receipts:?}"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn approval_allow_spawns_and_once_is_not_reused_across_reverifications() {
    // (A) [Allow, Allow]: two verification runs -> two broker asks, second actually runs.
    let fixture = Fixture::new("once-allow-allow");
    let deliverable = fixture.workspace.join("out.txt");
    let runs_log = fixture.root.join("once-a-runs.log");
    let check_script = script_file(
        &fixture.workspace,
        "once-check-a",
        &format!(
            "echo run>> \"{runs}\"\r\nfindstr /C:\"good\" \"{target}\" >nul\r\nif errorlevel 1 (\r\necho ONCE_STDERR missing 1>&2\r\nexit /b 7\r\n)\r\nexit /b 0",
            runs = display(&runs_log),
            target = display(&deliverable)
        ),
        &format!(
            "echo run >> '{}'\nif ! grep -q good '{}'; then\n  echo ONCE_STDERR missing >&2\n  exit 7\nfi\nexit 0",
            display(&runs_log),
            display(&deliverable)
        ),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    let cand = candidate_argv(&prog, &args);
    let (broker, log) =
        RecordingApprovalBroker::new(vec![ApprovalDecision::Allow, ApprovalDecision::Allow]);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "good"),
        exec_call(&prog, &args),
        write_call(&deliverable, "bad"),
        text("draft"),
        candidate_spec_reply(cand.clone(), &fixture.workspace, 0),
        write_call(&deliverable, "good"),
        text("fixed"),
    ]));
    let report = fixture
        .run(provider.clone(), move |s| {
            s.approvals = broker;
        })
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert_eq!(
        line_count(&runs_log),
        3,
        "1 exec.run + 2 verifier child runs"
    );
    assert_eq!(log.lock().unwrap().len(), 2, "each spawn asks broker once");
    {
        let reqs = log.lock().unwrap();
        assert_ne!(reqs[0].request_id, reqs[1].request_id);
        assert_ne!(reqs[0].notification_id, reqs[1].notification_id);
        assert_eq!(
            reqs[0].target_digest, reqs[1].target_digest,
            "identical target still re-asked (once approval never reused)"
        );
        assert_ne!(reqs[0].target_digest, "");
    }
    assert_eq!(fixture.verification_records().len(), 2);
    assert!(fixture.branch_approval_receipts().len() >= 2);
    // Supplement approvals must not be emitted through the tool PermissionDecision path.
    let supp_req_ids: Vec<String> = log
        .lock()
        .unwrap()
        .iter()
        .map(|r| r.request_id.clone())
        .collect();
    for pd in fixture.permission_decision_payloads() {
        for id in &supp_req_ids {
            assert!(
                pd["requestId"].as_str() != Some(id.as_str()),
                "no fake PermissionDecision for supplement ask: {pd}"
            );
        }
    }

    // (B) [Allow, Deny]: first verify allowed and failed; follow-up re-verification asks
    // again and is denied -> never spawns a second time, writes no new evidence.
    let fixture_b = Fixture::new("once-allow-deny");
    let deliverable_b = fixture_b.workspace.join("out.txt");
    let runs_log_b = fixture_b.root.join("once-b-runs.log");
    let check_b = script_file(
        &fixture_b.workspace,
        "once-check-b",
        &format!(
            "echo run>> \"{runs}\"\r\nfindstr /C:\"good\" \"{target}\" >nul\r\nif errorlevel 1 (\r\necho ONCE_STDERR missing 1>&2\r\nexit /b 7\r\n)\r\nexit /b 0",
            runs = display(&runs_log_b),
            target = display(&deliverable_b)
        ),
        &format!(
            "echo run >> '{}'\nif ! grep -q good '{}'; then\n  echo ONCE_STDERR missing >&2\n  exit 7\nfi\nexit 0",
            display(&runs_log_b),
            display(&deliverable_b)
        ),
    );
    let (prog_b, args_b) = exec_parts(&check_b, &[]);
    let cand_b = candidate_argv(&prog_b, &args_b);
    let (broker_b, log_b) =
        RecordingApprovalBroker::new(vec![ApprovalDecision::Allow, ApprovalDecision::Deny]);
    let provider_b = Arc::new(Scripted::new(vec![
        write_call(&deliverable_b, "good"),
        exec_call(&prog_b, &args_b),
        write_call(&deliverable_b, "bad"),
        text("draft"),
        candidate_spec_reply(cand_b, &fixture_b.workspace, 0),
        write_call(&deliverable_b, "good"),
        text("fixed"),
    ]));
    let report_b = fixture_b
        .run(provider_b.clone(), move |s| {
            s.approvals = broker_b;
        })
        .await;
    assert_eq!(
        log_b.lock().unwrap().len(),
        2,
        "second verify asked broker again"
    );
    assert_eq!(
        line_count(&runs_log_b),
        2,
        "second denied verify must never spawn (1 exec.run + 1 first verify only)"
    );
    assert_eq!(
        fixture_b.verification_records().len(),
        1,
        "denied second verify writes no new evidence"
    );
    assert_ne!(
        report_b.terminal_state,
        TerminalState::Completed,
        "{report_b:?}"
    );
    assert_ne!(
        report_b.reason_codes[0].code, "verification_inconclusive",
        "refusal is not unavailable/inconclusive: {report_b:?}"
    );
    let detail = report_b.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("模型补选未获批准"),
        "reason detail names unapproved re-verification: {detail}"
    );
    assert!(
        detail.contains("selected by the model") && detail.contains("exec.run"),
        "the earlier supplemented verdict keeps its provenance: {detail}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn unattended_refusing_broker_blocks_and_noninteractive_still_asks() {
    // (A) interactive=false + ui_available=false still consults the broker. The default
    // RefusingBroker fails closed; a host's explicit Allow must get the same chance to answer.
    let fixture = Fixture::new("no-ui-fail-closed");
    let marker = fixture.root.join("no-ui-marker.txt");
    let flag = fixture.root.join("no-ui-flag.txt");
    let deliverable = fixture.workspace.join("out.txt");
    let script = marker_gate_script(&fixture.workspace, "no-ui-gate", &flag, &marker);
    let (prog, args) = exec_parts(&script, &[]);
    let cand = candidate_argv(&prog, &args);
    let (broker, log) = SupplementRefusingBroker::new();
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "content"),
        exec_call(&prog, &args),
        text("done"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
    ]));
    let report = fixture
        .run(provider.clone(), move |s| {
            // Tool policy lets the prior exec.run run so a candidate exists; the
            // supplemented verification gate must still fail closed on its own.
            s.config.mode = PermissionMode::Yolo;
            s.exec_tier = Some(pet_permission::ExecTier::HostAuto);
            s.config.interactive = false;
            s.config.ui_available = false;
            s.approvals = broker;
        })
        .await;
    assert_clean_unapproved_unverified(&fixture, &report, &marker);
    assert_eq!(
        log.lock().unwrap().len(),
        1,
        "an unattended turn still consults its broker; refusal, not UI absence, blocks execution"
    );
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("模型补选未获批准") && detail.contains("Deny"),
        "detail names the broker's actual refusal: {detail}"
    );
    assert!(fixture
        .branch_approval_receipts()
        .iter()
        .any(
            |r| r["reason"].as_str().unwrap_or("").contains("decision=Deny")
                && r["responderConnectionId"].is_null()
        ));

    // (B) interactive=false but ui_available=true: must still ask the broker (never
    // `if !interactive { allow }`), and the default RefusingBroker denies it.
    let fixture_b = Fixture::new("noninteractive-refusing");
    let marker_b = fixture_b.root.join("noninteractive-marker.txt");
    let flag_b = fixture_b.root.join("noninteractive-flag.txt");
    let deliverable_b = fixture_b.workspace.join("out.txt");
    let script_b = marker_gate_script(
        &fixture_b.workspace,
        "noninteractive-gate",
        &flag_b,
        &marker_b,
    );
    let (prog_b, args_b) = exec_parts(&script_b, &[]);
    let cand_b = candidate_argv(&prog_b, &args_b);
    let (broker_b, log_b) = SupplementRefusingBroker::new();
    let provider_b = Arc::new(Scripted::new(vec![
        write_call(&deliverable_b, "content"),
        exec_call(&prog_b, &args_b),
        text("done"),
        candidate_spec_reply(cand_b, &fixture_b.workspace, 0),
    ]));
    let report_b = fixture_b
        .run(provider_b.clone(), move |s| {
            s.config.mode = PermissionMode::Yolo;
            s.exec_tier = Some(pet_permission::ExecTier::HostAuto);
            s.config.interactive = false;
            s.config.ui_available = true;
            s.approvals = broker_b;
        })
        .await;
    assert_clean_unapproved_unverified(&fixture_b, &report_b, &marker_b);
    assert_eq!(
        log_b.lock().unwrap().len(),
        1,
        "non-interactive must still consult broker, never auto-allow"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn unattended_host_allow_broker_permits_supplemented_verification() {
    let fixture = Fixture::new("unattended-host-allow");
    let marker = fixture.root.join("unattended-allow-marker.txt");
    let flag = fixture.root.join("unattended-allow-flag.txt");
    let deliverable = fixture.workspace.join("out.txt");
    let script = marker_gate_script(&fixture.workspace, "unattended-allow-gate", &flag, &marker);
    let (prog, args) = exec_parts(&script, &[]);
    let cand = candidate_argv(&prog, &args);
    let (broker, log) = RecordingApprovalBroker::new(vec![ApprovalDecision::Allow]);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "content"),
        exec_call(&prog, &args),
        text("done"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
    ]));
    let report = fixture
        .run(provider, move |s| {
            s.config.mode = PermissionMode::Yolo;
            s.exec_tier = Some(pet_permission::ExecTier::HostAuto);
            s.config.interactive = false;
            s.config.ui_available = false;
            s.approvals = broker;
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert!(
        marker.is_file(),
        "the explicitly allowed host broker permits the verification run"
    );
    assert_eq!(log.lock().unwrap().len(), 1, "the host was asked once");
    assert_eq!(fixture.verification_records().len(), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn budget_path_denied_supplement_preserves_budget_terminal_and_snapshot() {
    let fixture = Fixture::new("budget-denied-supp");
    let deliverable = fixture.workspace.join("out.txt");
    let runs_log = fixture.root.join("budget-denied-runs.log");
    let check_script = script_file(
        &fixture.workspace,
        "budget-denied-check",
        &format!(
            "echo run>> \"{runs}\"\r\nfindstr /C:\"good\" \"{target}\" >nul\r\nif errorlevel 1 (\r\necho BUDGET_DENY_STDERR 1>&2\r\nexit /b 7\r\n)\r\nexit /b 0",
            runs = display(&runs_log),
            target = display(&deliverable)
        ),
        &format!(
            "echo run >> '{}'\nif ! grep -q good '{}'; then\n  echo BUDGET_DENY_STDERR >&2\n  exit 7\nfi\nexit 0",
            display(&runs_log),
            display(&deliverable)
        ),
    );
    let (prog, args) = exec_parts(&check_script, &[]);
    let cand = candidate_argv(&prog, &args);
    let (broker, log) =
        RecordingApprovalBroker::new(vec![ApprovalDecision::Allow, ApprovalDecision::Deny]);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "good"),
        exec_call(&prog, &args),
        write_call(&deliverable, "bad"),
        text("draft answer"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
        write_call(&fixture.workspace.join("f1.txt"), "1"),
        write_call(&fixture.workspace.join("f2.txt"), "2"),
        write_call(&fixture.workspace.join("f3.txt"), "3"),
        text("budget wrap-up words"),
    ]));
    let report = fixture
        .run(provider.clone(), move |s| {
            s.config.budget.max_model_requests = Some(8);
            s.config.verification_follow_up_limit = 2;
            s.approvals = broker;
        })
        .await;
    assert_eq!(
        log.lock().unwrap().len(),
        2,
        "second verification gate asked broker inside budget stop path"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "budget path keeps original budget terminal, not inconclusive or unverified: {report:?}"
    );
    assert_eq!(
        report.reason_codes[0].code, "budget_user_limit",
        "budget reason code preserved: {:?}",
        report.reason_codes
    );
    assert!(
        report
            .reason_codes
            .iter()
            .all(|c| c.code != "verification_inconclusive"),
        "refusal must never be disguised as verification_inconclusive: {:?}",
        report.reason_codes
    );
    assert!(
        report.terminal_event.payload["budgetSnapshotRef"].is_object(),
        "budget snapshot must be preserved: {}",
        report.terminal_event.payload
    );
    assert!(report.verification_id.is_none(), "{report:?}");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or("");
    assert!(
        detail.contains("模型补选未获批准"),
        "budget reason detail names unapproved model supplement: {detail}"
    );
    assert_eq!(
        line_count(&runs_log),
        2,
        "denied budget-path verification never spawned (1 exec.run + 1 first verify)"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn cancel_during_supplement_approval_never_spawns() {
    let fixture = Fixture::new("cancel-during-approval");
    let marker = fixture.root.join("cancel-marker.txt");
    let flag = fixture.root.join("cancel-flag.txt");
    let deliverable = fixture.workspace.join("out.txt");
    let script = marker_gate_script(&fixture.workspace, "cancel-gate", &flag, &marker);
    let (prog, args) = exec_parts(&script, &[]);
    let cand = candidate_argv(&prog, &args);

    let cancel_token = CancelToken::new();
    let broker_inner = RecordingApprovalBroker {
        decisions: Mutex::new(vec![ApprovalDecision::Allow].into()),
        log: Arc::new(Mutex::new(Vec::new())),
        fallback: ScriptedBroker::new(ApprovalDecision::Allow),
        cancel_token: Mutex::new(Some(cancel_token.clone())),
    };
    let log = Arc::clone(&broker_inner.log);
    let broker = Arc::new(broker_inner);
    let provider = Arc::new(Scripted::new(vec![
        write_call(&deliverable, "content"),
        exec_call(&prog, &args),
        text("done"),
        candidate_spec_reply(cand, &fixture.workspace, 0),
    ]));
    let report = fixture
        .run(provider.clone(), move |s| {
            s.cancel = cancel_token;
            s.approvals = broker;
        })
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{report:?}"
    );
    assert!(
        !marker.exists(),
        "no spawn after cancellation even if broker said Allow"
    );
    assert!(
        fixture.verification_records().is_empty(),
        "no evidence after cancel"
    );
    assert_eq!(log.lock().unwrap().len(), 1);
}
