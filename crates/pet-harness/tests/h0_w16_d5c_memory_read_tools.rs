//! W16-D5C: what the turn's memory budget left out, the model can *read*.
//!
//! The prompt carries remembered facts up to a budget (24 rows, 4 KiB, 64 rows read per
//! scope). Until this batch the count of what did not fit ("N more remembered entries did not
//! fit this turn's budget") was the end of the road: the model's only memory verb was
//! `memory.remember`, while `memory.query` / `memory.read` were RPC verbs a *client* spoke.
//! So "the assistant remembers it" was true of the settings page and false of the turn.
//!
//! These cases run one real turn each — `Harness`, the loop, the tool table, the store, the
//! permission layer — and read the two things a model can actually observe: the request it was
//! sent and the tool answer it was given back. Only the provider is scripted.
//!
//! * the rows the section omitted are reachable through the tool, and the page says how many
//!   it showed;
//! * `scope` and `query` narrow the page, and a default page is exactly the scopes the section
//!   was built from;
//! * another project's row is neither listed nor readable by id — the id is not an oracle;
//! * an empty page says which scopes it looked at instead of "nothing is remembered";
//! * the page size is bounded, and an out-of-range one is refused with the bound named;
//! * none of it asks for approval: the turn runs with a refusing approval broker, which is what
//!   a headless turn is, so a call that needed a human would be denied instead of answered.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::{Harness, HarnessConfig, HOST_CONTEXT_VERSION};
use pet_kernel::memory::{MemoryKind, MemoryOrigin};
use pet_kernel::ports::{ProviderRequest, Role};
use pet_kernel::CancelToken;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::memory::{
    MemoryDraft, MemoryMutation, MemoryMutationOutcome, MemoryOperation, MemoryScope,
};

const WORKSPACE_ID: &str = "workspace:one";

fn temp_root(label: &str) -> PathBuf {
    static COUNTER: AtomicUsize = AtomicUsize::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-harness-memory-read-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Fixture {
    root: PathBuf,
    harness: Arc<Harness>,
    provider: Arc<ScriptedProvider>,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn fixture(label: &str, script: Script) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workspace_id = WORKSPACE_ID.to_string();
    // The capability snapshot's environment tail is a host fact with nothing to do with this
    // file; leaving it off keeps the assertions about the memory section about the memory
    // section.
    config.loop_config.environment_tail = false;
    let provider = Arc::new(ScriptedProvider::new(script));
    let harness = Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_provider(provider.clone()),
    );
    Fixture {
        root,
        harness,
        provider,
    }
}

impl Fixture {
    /// One row, written through the store's own mutation path (both gates apply). Returns the
    /// id the row was given, so a test can ask for it by name.
    fn remember(&self, key: &str, scope: MemoryScope, scope_id: &str, text: &str) -> String {
        let outcome = self
            .harness
            .store()
            .memory_mutate(MemoryMutation {
                mutation_id: format!("mutation:{key}"),
                user_profile_id: self.harness.store().profile_id().to_string(),
                expected_revision: None,
                operation: MemoryOperation::Add,
                draft: Some(MemoryDraft {
                    scope,
                    scope_id: scope_id.to_string(),
                    kind: MemoryKind::Fact,
                    text: text.to_string(),
                    origin: MemoryOrigin::ExplicitUser,
                    source_refs: Vec::new(),
                    subject_key: None,
                    predicate_key: None,
                    valid_from: None,
                    valid_until: None,
                    pinned: false,
                    observed_at: Some("2026-11-16T07:00:00.000Z".to_string()),
                    source_digest: None,
                    source_path: None,
                }),
            })
            .expect("memory write");
        match outcome {
            MemoryMutationOutcome::Applied(entry) => entry.id,
            other => panic!("memory write was not applied: {other:?}"),
        }
    }

    /// One real turn; every request it sent, in order. The control is the headless one —
    /// a refusing approval broker — because "does this need a human?" is one of the questions
    /// these cases answer.
    async fn run(&self) -> Vec<ProviderRequest> {
        let request = json!({
            "text": "看看你记得什么",
            "context": {"version": HOST_CONTEXT_VERSION, "system": "Host rules for the fixture."}
        });
        self.harness
            .run_once(
                self.harness
                    .instance_identity()
                    .with_turn("turn:memory-read"),
                "submission:memory-read",
                &request,
                pet_loop::TurnControl::headless(CancelToken::new()),
            )
            .await
            .expect("the turn runs");
        self.provider.requests()
    }
}

fn system_text(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .filter(|message| message.role == Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

/// Everything the tools answered, as one string: the tool message body is what the model reads.
fn tool_text(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .filter(|message| message.role == Role::Tool)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

fn one_call(name: &str, arguments: Value) -> Script {
    Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: name.to_string(),
            arguments,
            delay_ms: None,
        }]),
        ScriptedTurn::text("读完了"),
    ])
}

/// The rows the section dropped are the rows the tool answers with — the dead end is gone.
#[tokio::test(flavor = "multi_thread")]
async fn the_rows_the_section_omitted_are_readable_through_the_tool() {
    let fixture = fixture("omitted", one_call("memory.query", json!({"limit": 50})));
    for index in 0..30 {
        fixture.remember(
            &format!("row-{index}"),
            MemoryScope::Workspace,
            WORKSPACE_ID,
            &format!("事实 {index:02} 是这个项目的约定"),
        );
    }
    let requests = fixture.run().await;
    assert_eq!(requests.len(), 2, "one tool call, then the answer");
    let offered = requests[0]
        .tools
        .iter()
        .map(|tool| tool.name.as_str())
        .collect::<Vec<_>>();
    assert!(
        offered.contains(&"memory.query") && offered.contains(&"memory.read"),
        "the read tools are offered in a real turn: {offered:?}"
    );

    let system = system_text(&requests[0]);
    let injected = (0..30)
        .filter(|index| system.contains(&format!("事实 {index:02}")))
        .count();
    assert_eq!(
        injected, 24,
        "the section carries its budget, so the rest is exactly what a read tool is for: {system}"
    );
    assert!(
        system.contains("6 more remembered entries did not fit this turn's budget"),
        "the count is stated, not swallowed: {system}"
    );

    let answer = tool_text(&requests[1]);
    assert!(answer.contains("status: ok"), "{answer}");
    assert!(answer.contains("shown: 30"), "{answer}");
    assert!(
        answer.contains("more: 0"),
        "the page is the whole answer: {answer}"
    );
    for index in 0..30 {
        assert!(
            answer.contains(&format!("事实 {index:02}")),
            "row {index} has to be readable, including the six the section dropped: {answer}"
        );
    }
}

/// `scope` and `query` narrow the page, and a narrowed page does not wander into another row.
#[tokio::test(flavor = "multi_thread")]
async fn a_scope_and_a_keyword_narrow_what_one_page_answers() {
    let fixture = fixture(
        "narrow",
        one_call(
            "memory.query",
            json!({"scope": "workspace", "query": "pnpm"}),
        ),
    );
    fixture.remember(
        "mine",
        MemoryScope::Workspace,
        WORKSPACE_ID,
        "这个项目用 pnpm 构建",
    );
    fixture.remember(
        "cargo",
        MemoryScope::Workspace,
        WORKSPACE_ID,
        "这个项目的测试用 cargo",
    );
    fixture.remember(
        "other-project",
        MemoryScope::Workspace,
        "workspace:two",
        "另一个项目也用 pnpm",
    );
    fixture.remember(
        "preference",
        MemoryScope::User,
        "ignored-by-the-authority",
        "用户偏好深色主题",
    );
    let requests = fixture.run().await;
    let answer = tool_text(&requests[1]);
    assert!(answer.contains("这个项目用 pnpm 构建"), "{answer}");
    assert!(answer.contains("shown: 1"), "{answer}");
    assert!(
        !answer.contains("另一个项目也用 pnpm"),
        "another project's row is not in a workspace page: {answer}"
    );
    assert!(
        !answer.contains("用户偏好深色主题"),
        "a workspace page does not carry the shared profile: {answer}"
    );
    assert!(
        !answer.contains("测试用 cargo"),
        "the keyword is a filter, not a suggestion: {answer}"
    );
    assert!(answer.contains("scopes: workspace"), "{answer}");
}

/// Another project's row is not in the page, and an id this turn cannot see answers the same
/// as an id that does not exist.
///
/// The id path is also pinned twice below the turn: `pet_harness::memory_read` against a real
/// store, and `pet_tools::memory_read` against a source that answers from another scope. This
/// case pins the wiring — the tools a real turn is offered are the ones that read.
#[tokio::test(flavor = "multi_thread")]
async fn another_projects_row_is_not_in_the_page() {
    let fixture = fixture(
        "isolation",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "memory.query".to_string(),
                    arguments: json!({"query": "私事"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "memory.read".to_string(),
                    arguments: json!({"entryId": "mem:not-an-id-this-turn-can-see"}),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("没有"),
        ]),
    );
    fixture.remember(
        "foreign",
        MemoryScope::Workspace,
        "workspace:two",
        "另一个项目的私事",
    );
    fixture.remember(
        "mine",
        MemoryScope::Workspace,
        WORKSPACE_ID,
        "这个项目用 pnpm 构建",
    );
    let requests = fixture.run().await;
    let answer = tool_text(&requests[1]);
    assert!(
        !answer.contains("另一个项目的私事"),
        "a row from another workspace is never shown: {answer}"
    );
    assert!(
        answer.contains("status: empty"),
        "the keyword match in another workspace is not a match here: {answer}"
    );
    assert!(
        answer.contains("status: not-visible"),
        "an id that is not this turn's answers like one that does not exist: {answer}"
    );
}

/// An empty page explains itself instead of claiming the user never said anything.
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_page_names_the_scopes_it_looked_at() {
    let fixture = fixture("empty", one_call("memory.query", json!({})));
    let requests = fixture.run().await;
    let answer = tool_text(&requests[1]);
    assert!(answer.contains("status: empty"), "{answer}");
    assert!(answer.contains("scopes: user, workspace"), "{answer}");
    assert!(
        answer.contains("does not say the user never told"),
        "an empty answer is about these scopes, not about the user's memory: {answer}"
    );
}

/// The page size is bounded, and a call outside the bound is refused with the bound named.
#[tokio::test(flavor = "multi_thread")]
async fn an_out_of_range_page_is_refused_with_the_bound_named() {
    let fixture = fixture("limit", one_call("memory.query", json!({"limit": 51})));
    fixture.remember(
        "one",
        MemoryScope::Workspace,
        WORKSPACE_ID,
        "这个项目用 pnpm 构建",
    );
    let requests = fixture.run().await;
    let answer = tool_text(&requests[1]);
    assert!(
        answer.contains("limit must be between 1 and 50"),
        "the bound is stated in the refusal: {answer}"
    );
    assert!(
        !answer.contains("这个项目用 pnpm 构建"),
        "a refused call reads no row: {answer}"
    );
}
