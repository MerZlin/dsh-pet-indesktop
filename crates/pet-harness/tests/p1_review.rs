//! P1-16: the independent review — a second model call that reads the real material.
//!
//! These tests hold the five claims the module makes:
//!
//! 1. the material is read from disk, not from the model's word — a diff that flips a
//!    boundary (`>=` to `>`) reaches the reviewer, and a finding about it survives into the
//!    evidence pointing at the file it names;
//! 2. a clean change is a `pass`, and its evidence reads back from its content address;
//! 3. an answer outside the schema is `unclear` with the raw text kept — never a `pass`;
//! 4. the request carries no tools and none of the conversation that produced the work;
//! 5. a workspace with no repository falls back to the files this turn's own durable
//!    records name as written, each read whole.
//!
//! Everything runs against a real store on a temporary root and a real `git` repository
//! where a repository is what is being tested. The reviewer is a scripted provider: what is
//! under test here is the pipeline around the model — that the material is real, that the
//! request is isolated, that an unreadable answer cannot become a green light, and that the
//! conclusion is durable evidence rather than a sentence.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;

use pet_harness::review::{
    output_budget, read_review, review_turn, review_turn_with_budget, MaterialSource, ParseState,
    ReviewBudget, ReviewError, ReviewEvidence, ReviewSubject, ReviewVerdict, Severity,
    DEFAULT_REVIEW_IDLE_MS,
};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{
    Category, EffectClass, Outcome, PairState, TargetKind, ToolArtifactEntry, ToolArtifactSummary,
    ToolCallPayload, ToolResultPayload, ToolTarget, VersionState,
};
use pet_kernel::ports::Provider;
use pet_kernel::{CancelToken, Identity, Role};
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{NewEvent, Store, StoreOptions};

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const SESSION: &str = "session:review";
const BRANCH: &str = "branch:main";

#[path = "../../../test-support/non_git_temp.rs"]
mod non_git_temp;

fn temp_root(label: &str) -> PathBuf {
    let name = format!(
        "pet-review-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    non_git_temp::create_root(&name, true)
}

fn identity() -> Identity {
    Identity::new(
        "profile:test",
        "instance:review",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn("turn:t1")
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:review",
        1,
    ))
    .expect("store opens")
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// The scripted reviewer: one answer, and the request it was asked with.
struct Reviewer {
    provider: Arc<dyn Provider>,
    scripted: Arc<ScriptedProvider>,
}

impl Reviewer {
    fn answering(answer: &str) -> Reviewer {
        let scripted = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text(answer),
        ])));
        Reviewer {
            provider: scripted.clone(),
            scripted,
        }
    }

    fn asked(&self) -> pet_kernel::ports::ProviderRequest {
        self.scripted
            .last_request()
            .expect("the reviewer was asked")
    }

    fn prompt(&self) -> String {
        self.asked()
            .messages
            .iter()
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
            .join("\n")
    }
}

async fn review(
    reviewer: &Reviewer,
    store: &Store,
    workspace: &Path,
) -> Result<ReviewEvidence, ReviewError> {
    let subject = ReviewSubject::new(identity(), workspace);
    review_turn(&reviewer.provider, store, &subject, CancelToken::new()).await
}

/// A `git` invocation the test controls. The module under test runs its own `git` with a
/// scrubbed environment; the fixture is allowed the normal one, minus any global config
/// that would make a temp directory fail (an owned-by-someone-else guard, a commit signer).
fn git(dir: &Path, args: &[&str]) {
    let output = Command::new("git")
        .args([
            "-c",
            "safe.directory=*",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=pet-harness",
            "-c",
            "user.email=pet-harness@example.invalid",
            "-c",
            "gc.auto=0",
        ])
        .args(args)
        .current_dir(dir)
        .output()
        .expect("git runs");
    assert!(
        output.status.success(),
        "git {args:?} failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}

/// A repository whose one file is committed at `before`, then rewritten as `after`.
fn repo_with_change(label: &str, relative: &str, before: &str, after: &str) -> PathBuf {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    git(&workspace, &["init", "--quiet", "."]);
    let file = workspace.join(relative);
    std::fs::create_dir_all(file.parent().expect("parent")).expect("parent dir");
    std::fs::write(&file, before).expect("first write");
    git(&workspace, &["add", "-A"]);
    git(&workspace, &["commit", "--quiet", "-m", "the base state"]);
    std::fs::write(&file, after).expect("second write");
    workspace
}

fn review_audit(store: &Store, review_ref: &str) -> bool {
    store
        .audit_log(64)
        .expect("audit log")
        .into_iter()
        .any(|entry| entry.kind == "turn_review" && entry.detail["reviewRef"] == review_ref)
}

// ---------------------------------------------------------------------------
// 1. A real diff, a real finding
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_flipped_boundary_is_not_a_pass_and_the_finding_names_the_file() {
    let workspace = repo_with_change(
        "flip",
        "src/limit.rs",
        "pub fn in_range(n: i64, max: i64) -> bool {\n    if n >= 0 && n <= max {\n        true\n    } else {\n        false\n    }\n}\n",
        "pub fn in_range(n: i64, max: i64) -> bool {\n    if n > 0 && n <= max {\n        true\n    } else {\n        false\n    }\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let reviewer = Reviewer::answering(
        r#"{"verdict":"fail","findings":[{"path":"src/limit.rs","line":2,"severity":"error","message":"the lower bound became exclusive: n == 0 is now rejected"}]}"#,
    );

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    // The material is the diff, and the diff really holds the change.
    assert_eq!(
        evidence.record.material.source,
        MaterialSource::GitDiff,
        "{:?}",
        evidence.record.material
    );
    assert!(
        evidence
            .record
            .material
            .files
            .iter()
            .any(|file| file.ends_with("limit.rs")),
        "the material must name the changed file: {:?}",
        evidence.record.material.files
    );
    let prompt = reviewer.prompt();
    assert!(
        prompt.contains("if n > 0"),
        "the added line must reach the reviewer:\n{prompt}"
    );
    assert!(
        prompt.contains("if n >= 0"),
        "the removed line must reach the reviewer:\n{prompt}"
    );

    // The conclusion, and where it points.
    assert_eq!(evidence.record.verdict, ReviewVerdict::Fail);
    assert_eq!(evidence.record.findings.len(), 1);
    assert_eq!(evidence.record.findings[0].path, "src/limit.rs");
    assert_eq!(evidence.record.findings[0].line, Some(2));
    assert_eq!(evidence.record.findings[0].severity, Severity::Error);
    assert_eq!(evidence.record.parse.state, ParseState::Parsed);
    assert_eq!(evidence.record.turn_id, "turn:t1");

    // The evidence is content-addressed and findable after the fact.
    assert_eq!(
        evidence.review_ref,
        format!("blob:{}", evidence.review_digest)
    );
    let reread = read_review(&store, &evidence.review_ref).expect("the evidence reads back");
    assert_eq!(reread, evidence.record);
    assert!(
        review_audit(&store, &evidence.review_ref),
        "a restart must be able to find the review by its audit row"
    );
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

// ---------------------------------------------------------------------------
// 2. A clean change is a pass, and its evidence reads back
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_clean_change_passes_and_its_raw_answer_is_in_the_evidence() {
    let workspace = repo_with_change(
        "clean",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
        "/// Adds every value.\npub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let answer = r#"{"verdict":"pass","findings":[]}"#;
    let reviewer = Reviewer::answering(answer);

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    assert_eq!(evidence.record.verdict, ReviewVerdict::Pass);
    assert!(evidence.record.findings.is_empty());
    assert_eq!(evidence.record.parse.state, ParseState::Parsed);
    assert_eq!(evidence.record.raw, answer);
    assert_eq!(evidence.record.reason, None);
    assert_eq!(
        evidence.record.material.source,
        MaterialSource::GitDiff,
        "{:?}",
        evidence.record.material
    );
    assert!(!evidence.record.material.truncated);

    let reread = read_review(&store, &evidence.review_ref).expect("the evidence reads back");
    assert_eq!(reread.raw, answer, "the reviewer's own words are kept");
    assert_eq!(reread.verdict, ReviewVerdict::Pass);
    // The material digest is the material, not a summary of it.
    assert!(pet_kernel::canonical::is_digest(&reread.material.digest));
    assert!(reread.material.bytes > 0);
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

// ---------------------------------------------------------------------------
// 3. An answer this build cannot read is never a pass
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn an_answer_that_is_not_the_schema_is_unclear_and_keeps_the_raw_text() {
    let workspace = repo_with_change(
        "prose",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().copied().sum()\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let answer = "看起来没问题，可以合并。";
    let reviewer = Reviewer::answering(answer);

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    assert_eq!(
        evidence.record.verdict,
        ReviewVerdict::Unclear,
        "an unparsable answer is not a pass"
    );
    assert_eq!(evidence.record.parse.state, ParseState::Unparsable);
    assert!(
        evidence
            .record
            .parse
            .reason
            .as_deref()
            .unwrap_or_default()
            .contains("no_json_object"),
        "{:?}",
        evidence.record.parse
    );
    let reread = read_review(&store, &evidence.review_ref).expect("the evidence reads back");
    assert_eq!(
        reread.raw, answer,
        "the raw text is the evidence: a reader must be able to see what was said"
    );
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

#[tokio::test(flavor = "multi_thread")]
async fn an_invented_verdict_does_not_become_a_pass() {
    let workspace = repo_with_change(
        "invented",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().copied().sum()\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let reviewer = Reviewer::answering(r#"{"verdict":"lgtm","findings":[]}"#);

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    assert_eq!(evidence.record.verdict, ReviewVerdict::Unclear);
    assert_eq!(evidence.record.parse.state, ParseState::Unparsable);
    assert!(
        evidence
            .record
            .parse
            .reason
            .as_deref()
            .unwrap_or_default()
            .contains("unknown_verdict"),
        "{:?}",
        evidence.record.parse
    );
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_pass_that_also_reports_an_error_is_not_read_as_a_pass() {
    let workspace = repo_with_change(
        "contradiction",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().copied().sum()\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let reviewer = Reviewer::answering(
        r#"{"verdict":"pass","findings":[{"path":"src/sum.rs","severity":"error","message":"an overflow is unhandled"}]}"#,
    );

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    assert_eq!(evidence.record.verdict, ReviewVerdict::Unclear);
    assert_eq!(evidence.record.parse.state, ParseState::Parsed);
    assert!(
        evidence
            .record
            .reason
            .as_deref()
            .unwrap_or_default()
            .contains("contradictory_pass"),
        "{:?}",
        evidence.record.reason
    );
    assert_eq!(
        evidence.record.findings.len(),
        1,
        "the finding is kept, not dropped"
    );
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

// ---------------------------------------------------------------------------
// 4. The request is isolated
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_reviewer_request_carries_no_tools_and_no_conversation() {
    let workspace = repo_with_change(
        "isolation",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().copied().sum()\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let reviewer = Reviewer::answering(r#"{"verdict":"pass","findings":[]}"#);

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");
    let request = reviewer.asked();

    assert!(
        request.tools.is_empty(),
        "the reviewer must hold no tool: {:?}",
        request.tools
    );
    assert_eq!(
        request.messages.len(),
        1,
        "one message: the requirement and the material, nothing else"
    );
    assert_eq!(request.messages[0].role, Role::User);
    assert!(request.messages[0].tool_calls.is_empty());
    assert!(request.messages[0].images.is_empty());
    assert_eq!(
        request.max_tokens,
        output_budget(reviewer.provider.as_ref(), None),
        "the model's declared output ceiling is used unless a configured cap narrows it"
    );
    assert_eq!(evidence.record.reviewer.max_tokens, request.max_tokens);
    assert_eq!(
        request.deadline_ms, None,
        "no fixed wall-clock deadline by default"
    );
    assert_eq!(evidence.record.reviewer.deadline_ms, None);
    assert_eq!(
        evidence.record.reviewer.idle_ms,
        Some(DEFAULT_REVIEW_IDLE_MS)
    );
    // What the record says about the request is the request.
    assert_eq!(evidence.record.reviewer.tools_offered, 0);
    assert_eq!(evidence.record.reviewer.message_count, 1);
    assert!(!evidence.record.reviewer.conversation_context);
    assert_eq!(
        evidence.record.reviewer.provider_id, request.provider_id,
        "the record must name the provider the request went to"
    );
    // And the material is in the one message, not in a second turn.
    let prompt = reviewer.prompt();
    assert!(prompt.contains("Review requirement"), "{prompt}");
    assert!(prompt.contains("values.iter().copied()"), "{prompt}");
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_declared_large_output_ceiling_is_not_clipped_and_a_configured_cap_only_narrows() {
    let workspace = repo_with_change(
        "output-ceiling",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 { values.iter().sum() }\n",
        "pub fn sum(values: &[i64]) -> i64 { values.iter().copied().sum() }\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let scripted = Arc::new(ScriptedProvider::new(
        Script::new(vec![
            ScriptedTurn::text(r#"{"verdict":"pass","findings":[]}"#),
            ScriptedTurn::text(r#"{"verdict":"pass","findings":[]}"#),
            ScriptedTurn::text(r#"{"verdict":"pass","findings":[]}"#),
        ])
        .with_limits(pet_kernel::ports::ModelLimits {
            context_window: 1_048_576,
            max_output_tokens: 393_216,
        }),
    ));
    let provider: Arc<dyn Provider> = scripted.clone();

    let subject = ReviewSubject::new(identity(), &workspace);
    let evidence = review_turn_with_budget(
        &provider,
        &store,
        &subject,
        CancelToken::new(),
        &ReviewBudget::default(),
    )
    .await
    .expect("review");
    let asked = scripted.last_request().expect("the reviewer was asked");
    assert_eq!(
        asked.max_tokens, 393_216,
        "the model declares 393216 output tokens and no default ceiling may clip it"
    );
    assert_eq!(evidence.record.reviewer.max_tokens, 393_216);
    assert_eq!(asked.deadline_ms, None);
    assert_eq!(
        evidence.record.reviewer.idle_ms,
        Some(DEFAULT_REVIEW_IDLE_MS)
    );

    let capped = ReviewBudget {
        deadline_ms: Some(600_000),
        ..ReviewBudget::default()
    };
    let subject = ReviewSubject::new(identity().with_turn("turn:t2"), &workspace);
    let evidence =
        review_turn_with_budget(&provider, &store, &subject, CancelToken::new(), &capped)
            .await
            .expect("review");
    let asked = scripted.last_request().expect("the reviewer was asked");
    assert_eq!(asked.max_tokens, 393_216);
    assert_eq!(
        asked.deadline_ms,
        Some(600_000),
        "a configured long deadline reaches the provider as stated, not capped at 120s"
    );
    assert_eq!(evidence.record.reviewer.deadline_ms, Some(600_000));

    let narrowed = ReviewBudget {
        max_output_tokens: Some(4_096),
        ..ReviewBudget::default()
    };
    let subject = ReviewSubject::new(identity().with_turn("turn:t3"), &workspace);
    let evidence =
        review_turn_with_budget(&provider, &store, &subject, CancelToken::new(), &narrowed)
            .await
            .expect("review");
    let asked = scripted.last_request().expect("the reviewer was asked");
    assert_eq!(
        asked.max_tokens, 4_096,
        "an explicit cap only narrows the declaration"
    );
    assert_eq!(evidence.record.reviewer.max_tokens, 4_096);
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

#[tokio::test(flavor = "multi_thread")]
async fn the_review_idle_watch_stops_a_silent_stream_and_progress_resets_it() {
    struct IdleProvider {
        silent: bool,
    }

    impl Provider for IdleProvider {
        fn provider_id(&self) -> &str {
            "idle-reviewer"
        }
        fn default_model_id(&self) -> &str {
            "idle-model"
        }
        fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
            Some(pet_kernel::ports::ModelLimits {
                context_window: 8_192,
                max_output_tokens: 512,
            })
        }
        fn stream<'a>(
            &'a self,
            _request: pet_kernel::ports::ProviderRequest,
            sink: &'a mut dyn pet_kernel::ports::ProviderSink,
            _cancel: CancelToken,
        ) -> pet_kernel::ports::BoxFut<
            'a,
            Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
        > {
            Box::pin(async move {
                if self.silent {
                    return std::future::pending().await;
                }
                for _ in 0..3 {
                    tokio::time::sleep(std::time::Duration::from_millis(40)).await;
                    sink.on_wire_event();
                }
                sink.on_text(r#"{"verdict":"pass","findings":[]}"#);
                Ok(pet_kernel::ports::ProviderOutcome {
                    finish_reason: pet_kernel::ports::FinishReason::Stop,
                    usage: pet_kernel::ports::Usage::reported(1, 1),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                })
            })
        }
    }

    let workspace = repo_with_change(
        "idle-watch",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 { values.iter().sum() }
",
        "pub fn sum(values: &[i64]) -> i64 { values.iter().copied().sum() }
",
    );
    let store = open_store(workspace.parent().expect("root"));
    let budget = ReviewBudget {
        idle_ms: Some(80),
        ..ReviewBudget::default()
    };

    let silent: Arc<dyn Provider> = Arc::new(IdleProvider { silent: true });
    let subject = ReviewSubject::new(identity(), &workspace);
    let error = tokio::time::timeout(
        std::time::Duration::from_secs(2),
        review_turn_with_budget(&silent, &store, &subject, CancelToken::new(), &budget),
    )
    .await
    .expect("the idle watch stops a silent stream")
    .expect_err("a silent reviewer cannot produce evidence");
    let message = format!("{error:?}");
    assert!(message.contains("idle timeout"), "{message}");
    assert!(message.contains("80 ms"), "{message}");

    // Three wire events 40 ms apart exceed the 80 ms window in total, but every event
    // resets the idle clock, so the request lives to its answer.
    let live: Arc<dyn Provider> = Arc::new(IdleProvider { silent: false });
    let subject = ReviewSubject::new(identity().with_turn("turn:live"), &workspace);
    let evidence = tokio::time::timeout(
        std::time::Duration::from_secs(3),
        review_turn_with_budget(&live, &store, &subject, CancelToken::new(), &budget),
    )
    .await
    .expect("a progressing stream is not cut off")
    .expect("review");
    assert_eq!(evidence.record.verdict, ReviewVerdict::Pass);
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

// ---------------------------------------------------------------------------
// 5. A workspace with no repository: this turn's own write records
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_workspace_without_git_is_reviewed_from_the_turn_s_own_write_records() {
    let root = temp_root("no-git");
    let workspace = root.join("workspace");
    let written = workspace.join("notes").join("todo.md");
    std::fs::create_dir_all(written.parent().expect("parent")).expect("parent");
    std::fs::write(&written, "第一章 绪论\n边界判断要写清楚。\n").expect("write");
    let scanned = workspace.join("out").join("summary.txt");
    std::fs::create_dir_all(scanned.parent().expect("parent")).expect("parent");
    std::fs::write(&scanned, "summary produced by a script\n").expect("write");

    let store = open_store(&root);
    let operation = identity().with_operation("operation:write-1");
    store
        .append_events(vec![
            NewEvent::new(
                "event:review-call",
                Category::ToolCall,
                &operation,
                serde_json::to_value(ToolCallPayload {
                    operation_id: "operation:write-1".to_string(),
                    tool_name: "fs.write".to_string(),
                    tool_implementation_version: "1.0.0".to_string(),
                    arguments_digest: sha256_digest(b"{}"),
                    arguments_ref: None,
                    effect_class: EffectClass::Write,
                    declared_read_only: Some(false),
                    declared_concurrent_safe: Some(false),
                    timeout_ms: Some(5_000),
                    max_output_bytes: Some(1_048_576),
                    effective_cwd: None,
                    target: ToolTarget {
                        target_kind: TargetKind::File,
                        normalized_target: Some(display(&written)),
                        version_state: Some(VersionState::Present),
                        target_version: Some(Some(sha256_digest(b"the earlier draft"))),
                    },
                })
                .expect("tool call payload"),
            ),
            NewEvent::new(
                "event:review-result",
                Category::ToolResult,
                &operation,
                serde_json::to_value(ToolResultPayload {
                    operation_id: "operation:write-1".to_string(),
                    outcome: Outcome::Succeeded,
                    pair_state: PairState::Paired,
                    tool_name: None,
                    target: None,
                    output_ref: None,
                    output_digest: None,
                    summary: Some("the script reported success".to_string()),
                    exit_code: Some(0),
                    error_class: None,
                    truncated: Some(false),
                    execution_quiescent: Some(true),
                    late_notice: None,
                    media: None,
                    plan_revision: None,
                    artifacts: Some(ToolArtifactSummary {
                        version: "pet-workspace-changes-v1".to_string(),
                        complete: true,
                        source_complete: true,
                        root: display(&workspace),
                        added: vec![ToolArtifactEntry {
                            path: display(&scanned),
                            sha256: sha256_digest(b"summary produced by a script\n"),
                            bytes: 29,
                            previous_sha256: None,
                        }],
                        modified: Vec::new(),
                        removed: Vec::new(),
                        refused: Vec::new(),
                        dropped: pet_kernel::event::ToolArtifactDropped {
                            added: 0,
                            modified: 0,
                            removed: 0,
                            refused: 0,
                        },
                    }),
                })
                .expect("tool result payload"),
            ),
        ])
        .expect("seed events");
    store
        .publish_through(SESSION, BRANCH, u32::MAX as u64)
        .expect("publish");

    let reviewer = Reviewer::answering(r#"{"verdict":"fail","findings":[]}"#);
    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    assert_eq!(
        evidence.record.material.source,
        MaterialSource::TurnFiles,
        "{:?}",
        evidence.record.material
    );
    let mut files = evidence.record.material.files.clone();
    files.sort();
    assert_eq!(
        files,
        vec!["notes/todo.md".to_string(), "out/summary.txt".to_string()],
        "both a write target and an execution's own attribution must be reviewed"
    );
    let prompt = reviewer.prompt();
    assert!(
        prompt.contains("边界判断要写清楚。"),
        "the file's whole content must reach the reviewer:\n{prompt}"
    );
    assert!(prompt.contains("summary produced by a script"), "{prompt}");
    // The record says which view of the work this was.
    assert!(!evidence.record.material.files.is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_workspace_with_nothing_to_read_is_unclear_and_asks_no_model() {
    let root = temp_root("nothing");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let reviewer = Reviewer::answering(r#"{"verdict":"pass","findings":[]}"#);

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    assert_eq!(
        evidence.record.verdict,
        ReviewVerdict::Unclear,
        "nothing to read is not a pass"
    );
    assert_eq!(evidence.record.parse.state, ParseState::NotAttempted);
    assert_eq!(evidence.record.material.source, MaterialSource::Nothing);
    assert_eq!(
        reviewer.scripted.call_count(),
        0,
        "a review with no material must not spend a request"
    );
    // The record still exists: "asked and there was nothing" is a durable fact.
    let reread = read_review(&store, &evidence.review_ref).expect("the evidence reads back");
    assert_eq!(reread.verdict, ReviewVerdict::Unclear);
    let _ = std::fs::remove_dir_all(&root);
}

/// A repository whose whole deliverable is a **new** file: `git diff` is empty, so a review
/// that read only the diff would have nothing to judge and could say nothing true about it.
#[tokio::test(flavor = "multi_thread")]
async fn a_new_file_in_a_repository_is_reviewed_although_git_diff_is_empty() {
    let root = temp_root("untracked");
    let workspace = root.join("workspace");
    git(&workspace, &["init", "--quiet", "."]);
    let base = workspace.join("README.md");
    std::fs::write(&base, "the base state\n").expect("write");
    git(&workspace, &["add", "-A"]);
    git(&workspace, &["commit", "--quiet", "-m", "the base state"]);
    let created = workspace.join("src").join("new.rs");
    std::fs::create_dir_all(created.parent().expect("parent")).expect("parent");
    std::fs::write(&created, "pub fn limit(n: i64) -> bool {\n    n > 0\n}\n").expect("write");

    let diff = Command::new("git")
        .args(["-c", "safe.directory=*", "diff", "--no-color"])
        .current_dir(&workspace)
        .output()
        .expect("git diff");
    assert!(
        String::from_utf8_lossy(&diff.stdout).trim().is_empty(),
        "the fixture must have an empty diff for this case to mean anything"
    );

    let store = open_store(&root);
    let reviewer = Reviewer::answering(r#"{"verdict":"pass","findings":[]}"#);
    let evidence = review(&reviewer, &store, &workspace).await.expect("review");

    assert_eq!(
        evidence.record.material.source,
        MaterialSource::GitDiff,
        "the workspace is a repository, so the repository view is the one that is used"
    );
    assert!(
        evidence
            .record
            .material
            .files
            .iter()
            .any(|file| file.ends_with("new.rs")),
        "{:?}",
        evidence.record.material.files
    );
    let prompt = reviewer.prompt();
    assert!(
        prompt.contains("pub fn limit(n: i64)"),
        "an untracked file's content must reach the reviewer:\n{prompt}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// The harness entry point reaches the same flow
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_harness_entry_point_runs_the_same_flow() {
    let root = temp_root("harness");
    let workspace = root.join("workspace");
    let written = workspace.join("report.md");
    std::fs::write(&written, "# 报告\n第二节少了结论。\n").expect("write");

    let mut config = pet_harness::HarnessConfig::new(root.join("store"), &workspace);
    config.instance_id = format!("instance:review-{}", pet_kernel::time::now_epoch_millis());
    let reviewer = Reviewer::answering(r#"{"verdict":"fail","findings":[]}"#);
    let harness = pet_harness::Harness::open(config)
        .expect("harness opens")
        .with_provider(reviewer.provider.clone());
    let operation = identity().with_operation("operation:harness-write");
    harness
        .store()
        .append_events(vec![NewEvent::new(
            "event:harness-call",
            Category::ToolCall,
            &operation,
            serde_json::to_value(ToolCallPayload {
                operation_id: "operation:harness-write".to_string(),
                tool_name: "fs.write".to_string(),
                tool_implementation_version: "1.0.0".to_string(),
                arguments_digest: sha256_digest(b"{}"),
                arguments_ref: None,
                effect_class: EffectClass::Write,
                declared_read_only: Some(false),
                declared_concurrent_safe: Some(false),
                timeout_ms: Some(5_000),
                max_output_bytes: Some(1_048_576),
                effective_cwd: None,
                target: ToolTarget {
                    target_kind: TargetKind::File,
                    normalized_target: Some(display(&written)),
                    version_state: Some(VersionState::Present),
                    target_version: Some(Some(sha256_digest(b"the earlier draft"))),
                },
            })
            .expect("tool call payload"),
        )])
        .expect("seed");
    harness
        .store()
        .publish_through(SESSION, BRANCH, u32::MAX as u64)
        .expect("publish");

    let evidence = harness
        .review_turn(identity(), Some("goal:g1"), CancelToken::new())
        .await
        .expect("review through the harness");

    assert_eq!(evidence.record.verdict, ReviewVerdict::Fail);
    assert_eq!(evidence.record.goal_id.as_deref(), Some("goal:g1"));
    assert_eq!(
        evidence.record.material.source,
        MaterialSource::TurnFiles,
        "{:?}",
        evidence.record.material
    );
    assert!(reviewer.prompt().contains("第二节少了结论。"));
    let reread = read_review(harness.store(), &evidence.review_ref).expect("reads back");
    assert_eq!(reread.review_id, evidence.record.review_id);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// The refusals are refusals, not silent passes
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_reference_that_is_not_a_blob_ref_is_refused_by_name() {
    let root = temp_root("bad-ref");
    let store = open_store(&root);
    let error = read_review(&store, "review:abc").expect_err("not a blob ref");
    assert!(error.contains("blob:<sha256>"), "{error}");
    let error = read_review(&store, "blob:not-a-digest").expect_err("not a digest");
    assert!(error.contains("not a sha256 digest"), "{error}");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_subject_without_a_turn_is_refused_before_anything_is_read() {
    let root = temp_root("no-turn");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let reviewer = Reviewer::answering(r#"{"verdict":"pass","findings":[]}"#);
    let subject = ReviewSubject::new(
        Identity::new(
            "profile:test",
            "instance:review",
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        ),
        &workspace,
    );
    let error = review_turn(&reviewer.provider, &store, &subject, CancelToken::new())
        .await
        .expect_err("a review needs the turn it is about");
    assert!(
        matches!(error, ReviewError::NoTurn(_)),
        "unexpected error: {error}"
    );
    assert_eq!(reviewer.scripted.call_count(), 0);
    let _ = std::fs::remove_dir_all(&root);
}

/// The record shape a consumer may read: every field it is promised is in the JSON.
#[tokio::test(flavor = "multi_thread")]
async fn the_evidence_record_states_what_it_read_and_who_answered() {
    let workspace = repo_with_change(
        "shape",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().copied().sum()\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let reviewer = Reviewer::answering(r#"{"verdict":"pass","findings":[]}"#);

    let evidence = review(&reviewer, &store, &workspace).await.expect("review");
    let value: serde_json::Value =
        serde_json::from_slice(&store.get_blob(&evidence.review_digest).expect("blob"))
            .expect("json");
    for key in [
        "schemaVersion",
        "reviewId",
        "turnId",
        "verdict",
        "findings",
        "parse",
        "material",
        "reviewer",
        "raw",
        "recordedAt",
    ] {
        assert!(
            value.get(key).is_some(),
            "the record must state {key}: {value}"
        );
    }
    assert_eq!(value["schemaVersion"], "pet-review-evidence-v1");
    assert_eq!(value["material"]["source"], "git_diff");
    assert_eq!(value["reviewer"]["toolsOffered"], 0);
    // A record written by this build is the record this build reads.
    let reread = read_review(&store, &evidence.review_ref).expect("reads back");
    assert_eq!(
        serde_json::to_value(&reread).expect("serializes"),
        value,
        "the round trip must be byte-stable in content"
    );
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

/// A scripted provider that answers through the sink only (no `ProviderOutcome.text`) is
/// still an answer: the adapter's choice of channel must not decide the verdict.
#[tokio::test(flavor = "multi_thread")]
async fn an_answer_that_arrives_through_the_sink_is_parsed_too() {
    struct SinkOnly {
        text: String,
        seen: std::sync::Mutex<Option<pet_kernel::ports::ProviderRequest>>,
    }

    impl Provider for SinkOnly {
        fn provider_id(&self) -> &str {
            "sink-only"
        }
        fn default_model_id(&self) -> &str {
            "sink-model"
        }
        fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
            Some(pet_kernel::ports::ModelLimits {
                context_window: 8_192,
                max_output_tokens: 512,
            })
        }
        fn stream<'a>(
            &'a self,
            request: pet_kernel::ports::ProviderRequest,
            sink: &'a mut dyn pet_kernel::ports::ProviderSink,
            _cancel: CancelToken,
        ) -> pet_kernel::ports::BoxFut<
            'a,
            Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
        > {
            *self.seen.lock().expect("seen") = Some(request);
            sink.on_text(&self.text);
            Box::pin(async move {
                Ok(pet_kernel::ports::ProviderOutcome {
                    finish_reason: pet_kernel::FinishReason::Stop,
                    usage: pet_kernel::ports::Usage::reported(5, 5),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                })
            })
        }
    }

    let workspace = repo_with_change(
        "sink",
        "src/sum.rs",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().sum()\n}\n",
        "pub fn sum(values: &[i64]) -> i64 {\n    values.iter().copied().sum()\n}\n",
    );
    let store = open_store(workspace.parent().expect("root"));
    let provider: Arc<dyn Provider> = Arc::new(SinkOnly {
        text: r#"{"verdict":"pass","findings":[]}"#.to_string(),
        seen: std::sync::Mutex::new(None),
    });
    let subject = ReviewSubject::new(identity(), &workspace);

    let evidence = review_turn(&provider, &store, &subject, CancelToken::new())
        .await
        .expect("review");

    assert_eq!(evidence.record.verdict, ReviewVerdict::Pass);
    assert_eq!(evidence.record.raw, r#"{"verdict":"pass","findings":[]}"#);
    assert!(
        evidence.record.reviewer.max_tokens <= 512,
        "the ceiling is the model's when it is lower: {:?}",
        evidence.record.reviewer
    );
    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

/// The workspace may be a **subdirectory** of the repository, and then two `git` commands
/// answer in two different path bases: `git diff` prints repository-root-relative paths,
/// while `git status --porcelain` prints paths relative to the directory it ran in (that is
/// `status.relativePaths`, true by default). Joining a status path onto the repository root
/// reads a *different* file that happens to share the name — and hands the reviewer somebody
/// else's bytes under a heading that says these are the workspace's.
///
/// This is the case the first version of the module missed: every fixture had the workspace
/// at the repository root, where the two bases coincide.
#[tokio::test(flavor = "multi_thread")]
async fn a_workspace_below_the_repository_root_reads_its_own_untracked_file() {
    let root = temp_root("subdir");
    let repository = root.join("repository");
    let workspace = repository.join("sub");
    std::fs::create_dir_all(&workspace).expect("workspace");
    git(&repository, &["init", "--quiet", "."]);
    // A file **outside** the workspace with the same name the workspace's own file has: the
    // bug reads this one, so the assertion can tell the two apart by their contents.
    std::fs::write(
        repository.join("note.txt"),
        "the outer file, which is not the workspace's\n",
    )
    .expect("outer file");
    std::fs::write(workspace.join("note.txt"), "the workspace's own file\n").expect("inner file");

    let store = open_store(&root);
    let reviewer = Reviewer::answering(r#"{"verdict":"pass","findings":[]}"#);
    let evidence = review(&reviewer, &store, &workspace).await.expect("review");
    let prompt = reviewer.prompt();
    assert!(
        prompt.contains("the workspace's own file"),
        "the material must be the file inside the workspace:\n{prompt}"
    );
    assert!(
        !prompt.contains("the outer file, which is not the workspace's"),
        "reading the repository-root path instead is how the reviewer gets somebody else's \
         bytes:\n{prompt}"
    );
    assert_eq!(
        evidence.record.material.source,
        MaterialSource::GitDiff,
        "an untracked file is still git material: {:?}",
        evidence.record.material
    );
    let _ = std::fs::remove_dir_all(&root);
}
