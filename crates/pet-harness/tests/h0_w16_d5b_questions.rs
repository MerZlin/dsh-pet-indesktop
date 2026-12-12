//! W16-D5B: the model's own question to the person, as a durable interaction.
//!
//! §15.4 gives the client one state for it (`ask_user`: a card, "直接回答，或者选一个"),
//! and §16.4 gives the goal fold one status (`waiting_user`). Neither says how the *turn*
//! asks, and that is what these tests pin:
//!
//! * a question is a **tool call** (`user.ask`), so the answer reaches the model as that
//!   call's result — not as a statement the model has to be told to look for;
//! * the two facts (`question_pending`, `question_answered`) are **durable turn events**
//!   written by the same owner that writes every other turn fact, so a reconnected window
//!   rebuilds the same card from the record instead of asking the transport to remember;
//! * the in-process oneshot is only a waiter: an answer nobody waits for is refused
//!   (`-32043`), never parked and applied to a later turn;
//! * an unattended turn is **not asked**: the tool answers `unavailable` immediately and
//!   hands back the default the model declared, so a headless run cannot hang on a person
//!   who is not there;
//! * an answer is **not** a permission. The text travels verbatim and no approval, grant
//!   or policy change comes out of it.
//!
//! Everything here drives the real path: the harness backend, a real `serve_stream`
//! connection, the loop, the store. Only the provider is scripted.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::Identity;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

const SESSION: &str = "session:questions";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    static COUNTER: AtomicUsize = AtomicUsize::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-harness-questions-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn ask_call(question: &str, default_answer: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "user.ask".to_string(),
        arguments: json!({
            "question": question,
            "options": ["深色", "浅色"],
            "defaultAnswer": default_answer,
        }),
        delay_ms: None,
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    harness: Arc<Harness>,
    server: Arc<pet_rpc::Server>,
    client: Client,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn fixture_with<F>(label: &str, workflow: ApprovalPolicy, script: F) -> Fixture
where
    F: FnOnce(&std::path::Path) -> Script,
{
    build_fixture(label, workflow, script).await
}

async fn fixture(label: &str, workflow: ApprovalPolicy, script: Script) -> Fixture {
    build_fixture(label, workflow, |_| script).await
}

async fn build_fixture<F>(label: &str, workflow: ApprovalPolicy, script: F) -> Fixture
where
    F: FnOnce(&std::path::Path) -> Script,
{
    build_fixture_with_timeout(label, workflow, script, 20_000).await
}

async fn build_fixture_with_timeout<F>(
    label: &str,
    workflow: ApprovalPolicy,
    script: F,
    question_timeout_ms: u64,
) -> Fixture
where
    F: FnOnce(&std::path::Path) -> Script,
{
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let mut config = HarnessConfig::new(&root, &workspace);
    config.loop_config.approval_timeout_ms = 20_000;
    config.loop_config.question_timeout_ms = question_timeout_ms;
    let script = script(&workspace);
    let harness = Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(workflow)
            .with_provider(Arc::new(ScriptedProvider::new(script))),
    );
    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    let server_for_task = Arc::clone(&server);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server_for_task, server_side).await;
    });
    Fixture {
        root,
        workspace,
        harness,
        server,
        client: Client::new(client_side),
    }
}

impl Fixture {
    fn connect(&self) -> Client {
        let (server_side, client_side) = tokio::io::duplex(256 * 1024);
        let server = Arc::clone(&self.server);
        tokio::spawn(async move {
            let _ = pet_rpc::serve_stream(server, server_side).await;
        });
        Client::new(client_side)
    }

    fn identity_for(&self, session: &str) -> Identity {
        let config = self.harness.config();
        Identity::new(
            &config.profile_id,
            &config.instance_id,
            config.instance_epoch,
            &config.backend_id,
            session,
            BRANCH,
        )
    }

    fn identity(&self) -> Identity {
        self.identity_for(SESSION)
    }

    fn events_for(&self, session: &str) -> Vec<EventEnvelope> {
        self.harness
            .store()
            .read_events(session, BRANCH, 1, 500)
            .expect("read events")
    }

    fn category_for(&self, session: &str, category: Category) -> Vec<Value> {
        self.events_for(session)
            .into_iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload)
            .collect()
    }

    fn category(&self, category: Category) -> Vec<Value> {
        self.category_for(SESSION, category)
    }

    /// The rendered bytes of the tool result the turn recorded for one operation.
    fn tool_result_for(&self, session: &str, operation: &str) -> String {
        let payload = self
            .events_for(session)
            .into_iter()
            .find(|event| {
                event.category == Category::ToolResult
                    && event.payload["operationId"] == json!(operation)
            })
            .map(|event| event.payload)
            .unwrap_or_else(|| panic!("no tool result for {operation} in {session}"));
        let digest = payload["outputRef"]["digest"]
            .as_str()
            .expect("the result carries its output blob");
        let bytes = self
            .harness
            .store()
            .get_blob(digest)
            .expect("the result blob is readable");
        String::from_utf8_lossy(&bytes).to_string()
    }

    fn tool_result(&self, operation: &str) -> String {
        self.tool_result_for(SESSION, operation)
    }

    /// Waits until the named session reached a terminal, then returns it.
    async fn terminal_for(&self, session: &str) -> Value {
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            if let Some(payload) = self
                .events_for(session)
                .into_iter()
                .find(|event| event.category == Category::TurnTerminal)
                .map(|event| event.payload)
            {
                return payload;
            }
            assert!(
                Instant::now() < deadline,
                "the turn never reached a terminal"
            );
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    async fn terminal(&self) -> Value {
        self.terminal_for(SESSION).await
    }
}

impl Fixture {
    /// Submits a turn whose declared check passes, so a finished turn is `completed`.
    async fn submit(&mut self, identity: &Identity, submission_id: &str, text: &str) -> Value {
        let workspace = pet_kernel::paths::display_path(&self.workspace);
        self.client
            .submit_with_check(identity, submission_id, text, &workspace)
            .await
    }

    /// Submits once the branch admits a new turn.
    ///
    /// `terminal()` reads the **journal**, and the harness publishes the terminal record
    /// before it fans it out: the claim is settled on the fanout path ("settle before
    /// transport", `Harness::observe_claim_event`), so a submission made the instant the
    /// record appears can still meet "a turn is already running". Waiting for the admission
    /// itself keeps this a test of what the branch accepts rather than of when the record
    /// landed; the refused attempt created nothing, so asking again with the same submission
    /// id is the same request.
    async fn submit_admitted(
        &mut self,
        identity: &Identity,
        submission_id: &str,
        text: &str,
    ) -> Value {
        let workspace = pet_kernel::paths::display_path(&self.workspace);
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let reply = self
                .client
                .submit_with_check(identity, submission_id, text, &workspace)
                .await;
            if reply.get("result").is_some() {
                return reply;
            }
            let held = reply["error"]["message"]
                .as_str()
                .unwrap_or_default()
                .contains("already running");
            assert!(
                held,
                "the submission failed for a reason other than the branch's claim: {reply}"
            );
            assert!(
                Instant::now() < deadline,
                "the branch never admitted the next turn: {reply}"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }
}
impl Client {
    async fn ready(&mut self, identity: &Identity) {
        let hello = self.hello().await;
        assert_eq!(hello["result"]["kind"], "hello", "{hello}");
        let attach = self.attach(identity).await;
        assert_eq!(attach["result"]["kind"], "attach", "{attach}");
    }
}

fn card_parts(card: &Value) -> (String, String, u64) {
    let params = &card["params"];
    let question_id = params["questionId"]
        .as_str()
        .expect("the card names its question")
        .to_string();
    let operation = params["operationId"]
        .as_str()
        .expect("the card names its call")
        .to_string();
    let revision = params["questionRevision"]
        .as_u64()
        .expect("the card carries its revision");
    (question_id, operation, revision)
}

/// The answer a client sends, with the scope it read off the card.
///
/// A card names its own scope (session, branch, turn, call, request) and its revision, so a
/// client cannot answer a question it was not shown — every dimension here comes from the
/// frame, not from what the test happens to believe. `revision` is the card's unless a test
/// is deliberately naming another one.
fn respond_params(card: &Value, identity: &Identity, revision: u64, answer: &str) -> Value {
    let params = &card["params"];
    let mut scope = identity.to_value();
    if let Some(map) = scope.as_object_mut() {
        map.insert("turnId".to_string(), params["identity"]["turnId"].clone());
        map.insert("operationId".to_string(), params["operationId"].clone());
        map.insert("requestId".to_string(), params["requestId"].clone());
    }
    json!({
        "identity": scope,
        "questionId": params["questionId"],
        "questionRevision": revision,
        "answer": answer,
    })
}

/// The answer reaches the tool result verbatim, and the two durable facts agree.
#[tokio::test(flavor = "multi_thread")]
async fn the_answer_reaches_the_tool_result_verbatim() {
    let answer_text = "深色的，而且请不要动 ~/.ssh 里的任何东西";
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("界面用深色还是浅色？", "先按深色做")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("answered", ApprovalPolicy::Ask, script).await;
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let submitted = fixture
        .submit(&identity, "submission:ask-1", "按我的偏好调整界面")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");

    let card = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    assert_eq!(card["params"]["options"], json!(["深色", "浅色"]));
    assert_eq!(card["params"]["defaultAnswer"], json!("先按深色做"));
    let (question_id, operation, revision) = card_parts(&card);

    let replied = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card, &identity, revision, answer_text),
        )
        .await;
    assert_eq!(replied["result"]["kind"], "question", "{replied}");
    assert_eq!(replied["result"]["resolved"], json!(true), "{replied}");

    let terminal = fixture.terminal().await;
    assert_eq!(terminal["terminalState"], json!("completed"), "{terminal}");
    let text = fixture.tool_result(&operation);
    assert!(
        text.contains(answer_text),
        "the person's own words must reach the model verbatim: {text}"
    );

    let pending = fixture.category(Category::QuestionPending);
    assert_eq!(pending.len(), 1, "{pending:?}");
    assert_eq!(pending[0]["question"], json!("界面用深色还是浅色？"));
    assert_eq!(pending[0]["questionId"], json!(question_id));
    assert_eq!(pending[0]["operationId"], json!(operation));
    let answered = fixture.category(Category::QuestionAnswered);
    assert_eq!(answered.len(), 1, "{answered:?}");
    assert_eq!(answered[0]["status"], json!("answered"), "{answered:?}");
    assert_eq!(answered[0]["answer"], json!(answer_text));
    assert_eq!(answered[0]["questionRevision"], json!(revision));
    // The call is on the record as `allow` **without an approval block**: a question is not
    // a gate, so nobody was asked "may it?" before "what do you want?".
    for decision in fixture.category(Category::PermissionDecision) {
        assert!(
            decision.get("approval").is_none() || decision["approval"].is_null(),
            "a question is not an approval: {decision}"
        );
    }
}

/// The card publishes the scope its answer has to repeat back, whole.
///
/// `question_scope_fault` compares five dimensions — session, branch, turn, operation and
/// request — so a client that echoes `params.identity` verbatim must be answered. The
/// request id used to sit only *beside* `identity` (`params.requestId`), so the obvious
/// client was refused `-32042 not_attached` while the server's own error listed the request
/// id as what it expected (real-work eval F5, `run-goal2`, 2026-12-12).
#[tokio::test(flavor = "multi_thread")]
async fn a_card_answered_with_its_own_identity_verbatim_is_answered() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("界面用深色还是浅色？", "先按深色做")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("verbatim-identity", ApprovalPolicy::Ask, script).await;
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let submitted = fixture
        .submit(&identity, "submission:verbatim", "按我的偏好调整界面")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");

    let card = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let (_, _, revision) = card_parts(&card);
    let params = &card["params"];
    assert_eq!(
        params["identity"]["requestId"], params["requestId"],
        "the card's identity must carry the request it asks back: {card}"
    );

    // Nothing is added to the identity here: this is exactly the object the frame carried.
    let replied = fixture
        .client
        .call(
            "question.respond",
            json!({
                "identity": params["identity"].clone(),
                "questionId": params["questionId"],
                "questionRevision": revision,
                "answer": "深色",
            }),
        )
        .await;
    assert_eq!(replied["result"]["resolved"], json!(true), "{replied}");

    let terminal = fixture.terminal().await;
    assert_eq!(terminal["terminalState"], json!("completed"), "{terminal}");
}

#[tokio::test(flavor = "multi_thread")]
async fn an_undelivered_connection_cannot_consume_a_question() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("Which theme?", "dark")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("question-audience", ApprovalPolicy::Ask, script).await;
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let mut observer = fixture.connect();
    assert_eq!(observer.hello().await["result"]["kind"], "hello");
    let submitted = fixture
        .submit(&identity, "submission:audience", "theme")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");
    let card = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let (_, _, revision) = card_parts(&card);
    let denied = observer
        .call(
            "question.respond",
            respond_params(&card, &identity, revision, "observer"),
        )
        .await;
    assert_eq!(denied["error"]["code"], -32042, "{denied}");
    assert!(fixture.category(Category::QuestionAnswered).is_empty());

    let attached = observer.attach(&identity).await;
    assert_eq!(attached["result"]["kind"], "attach", "{attached}");
    let replayed = observer
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    assert_eq!(card_parts(&replayed), card_parts(&card));
    let allowed = observer
        .call(
            "question.respond",
            respond_params(&replayed, &identity, revision, "attached"),
        )
        .await;
    assert_eq!(allowed["result"]["resolved"], true, "{allowed}");
}

/// Nobody attached, so nobody asked: the tool says `unavailable` and hands back the
/// default the model declared. A headless run must not hang on a person who is absent.
#[tokio::test(flavor = "multi_thread")]
async fn an_unattended_turn_is_told_unavailable_and_keeps_going() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("用哪个字体？", "先用系统默认字体")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("unattended", ApprovalPolicy::Deny, script).await;
    let identity = fixture.identity();
    // Handshake only: this is the headless shape, with no subscription at all.
    let hello = fixture.client.hello().await;
    assert_eq!(hello["result"]["kind"], "hello", "{hello}");
    let submitted = fixture
        .submit(&identity, "submission:ask-2", "换个字体")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");

    let terminal = fixture.terminal().await;
    assert_eq!(terminal["terminalState"], json!("completed"), "{terminal}");
    let answered = fixture.category(Category::QuestionAnswered);
    assert_eq!(answered.len(), 1, "{answered:?}");
    assert_eq!(answered[0]["status"], json!("unavailable"), "{answered:?}");
    let operation = answered[0]["operationId"]
        .as_str()
        .expect("the answer names the call it answered");
    let text = fixture.tool_result(operation);
    assert!(text.contains("unavailable"), "{text}");
    assert!(
        text.contains("先用系统默认字体"),
        "the default the model declared has to come back to it: {text}"
    );
}

/// 到期不是"卡住"：没人回答 → 到点 → 工具结果带回**模型自己声明的默认**与"继续"指示 →
/// 回合 completed。这条与"用户点「按默认继续」立刻 respond"是两件事：这里**没有**任何
/// 人的答复（`QuestionAnswered.status == "expired"`），不许冒充用户答过。
#[tokio::test(flavor = "multi_thread")]
async fn an_expired_question_hands_back_the_declared_default_and_the_turn_completes() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("用哪个字体？", "先用系统默认字体")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture =
        build_fixture_with_timeout("expired", ApprovalPolicy::Ask, |_| script, 1_000).await;
    let identity = fixture.identity();
    // 连着，但**没有人回答**：这是"有界面却没人理"的那一档，不是 unattended。
    fixture.client.ready(&identity).await;
    let submitted = fixture
        .submit(&identity, "submission:ask-expired", "换个字体")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");

    let terminal = fixture.terminal().await;
    assert_eq!(
        terminal["terminalState"],
        json!("completed"),
        "到期之后回合要照常收口：{terminal}"
    );
    let answered = fixture.category(Category::QuestionAnswered);
    assert_eq!(answered.len(), 1, "{answered:?}");
    assert_eq!(answered[0]["status"], json!("expired"), "{answered:?}");
    assert!(
        answered[0]["answer"].is_null() || answered[0]["answer"] == json!(""),
        "到期不是用户答复：不许写一条用户说过的话 {answered:?}"
    );
    let operation = answered[0]["operationId"]
        .as_str()
        .expect("the answer names the call it answered");
    let text = fixture.tool_result(operation);
    assert!(text.contains("expired"), "{text}");
    assert!(
        text.contains("先用系统默认字体"),
        "声明的默认必须回到模型手里：{text}"
    );
    assert!(
        text.to_lowercase().contains("carry on") || text.contains("继续"),
        "到期之后要给「继续」的指示：{text}"
    );
}

/// A person who answers after the turn is over cannot change what the turn did.
#[tokio::test(flavor = "multi_thread")]
async fn a_late_answer_after_cancel_is_refused() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("要现在重启吗？", "先不重启")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("late", ApprovalPolicy::Ask, script).await;
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let submitted = fixture
        .submit(&identity, "submission:ask-3", "重启一下")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");
    let card = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let (_, _, revision) = card_parts(&card);

    let cancelled = fixture
        .client
        .call(
            "turn.cancel",
            json!({"identity": identity.to_value(), "reason": "user_stop"}),
        )
        .await;
    assert!(cancelled.get("result").is_some(), "{cancelled}");
    let terminal = fixture.terminal().await;
    assert_eq!(terminal["terminalState"], json!("cancelled"), "{terminal}");

    let late = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card, &identity, revision, "要重启"),
        )
        .await;
    assert_eq!(
        late["error"]["code"],
        json!(-32043),
        "an answer nobody waits for is refused, not parked: {late}"
    );
    let answered = fixture.category(Category::QuestionAnswered);
    assert_eq!(answered.len(), 1, "{answered:?}");
    assert_eq!(answered[0]["status"], json!("cancelled"), "{answered:?}");
    assert!(
        !answered
            .iter()
            .any(|payload| payload["answer"] == json!("要重启")),
        "the late answer must not be written as if the turn had received it: {answered:?}"
    );
}

/// The same question asked twice in one turn is one card, one person, one answer.
#[tokio::test(flavor = "multi_thread")]
async fn the_same_question_twice_in_one_turn_pops_one_card() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![
            ask_call("工作区放在哪个目录？", "先用当前工作区"),
            ask_call("工作区放在哪个目录？", "先用当前工作区"),
        ]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("duplicate", ApprovalPolicy::Ask, script).await;
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let submitted = fixture
        .submit(&identity, "submission:ask-4", "找个目录放")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");
    let card = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let (_, _, revision) = card_parts(&card);
    let answered = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card, &identity, revision, "放到 D:/work 里"),
        )
        .await;
    assert!(answered.get("result").is_some(), "{answered}");
    fixture.terminal().await;

    let pending = fixture.category(Category::QuestionPending);
    assert_eq!(
        pending.len(),
        1,
        "the person is asked once, not once per duplicate call: {pending:?}"
    );
    let operations: Vec<String> = fixture
        .category(Category::ToolCall)
        .iter()
        .filter_map(|call| call["operationId"].as_str().map(str::to_string))
        .collect();
    assert_eq!(operations.len(), 2, "{operations:?}");
    for operation in &operations {
        let text = fixture.tool_result(operation);
        assert!(
            text.contains("放到 D:/work 里"),
            "both calls see the same answer: {text}"
        );
    }
}

/// A card that names another revision is not this card, and answering it consumes
/// nothing: the live waiter still gets its answer.
#[tokio::test(flavor = "multi_thread")]
async fn a_stale_revision_is_refused_without_consuming_the_card() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("用哪个端口？", "先用 8080")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("revision", ApprovalPolicy::Ask, script).await;
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let submitted = fixture
        .submit(&identity, "submission:ask-5", "起个服务")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");
    let card = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let (_, operation, revision) = card_parts(&card);

    let stale = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card, &identity, revision + 7, "8081"),
        )
        .await;
    assert_eq!(
        stale["error"]["code"],
        json!(-32002),
        "a card that names another revision is not this card: {stale}"
    );
    assert_eq!(
        stale["error"]["data"]["currentRevision"],
        json!(revision),
        "{stale}"
    );

    let answered = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card, &identity, revision, "8090"),
        )
        .await;
    assert!(
        answered.get("result").is_some(),
        "the live card survives a stale answer: {answered}"
    );
    fixture.terminal().await;
    let text = fixture.tool_result(&operation);
    assert!(text.contains("8090"), "{text}");
}

/// A window that comes back rebuilds the same card instead of losing the question.
#[tokio::test(flavor = "multi_thread")]
async fn a_reconnected_window_rebuilds_the_same_card() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("要继续执行剩下的步骤吗？", "先停下等你")]),
        ScriptedTurn::text("done"),
    ]);
    let mut fixture = fixture("reconnect", ApprovalPolicy::Ask, script).await;
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let submitted = fixture.submit(&identity, "submission:ask-6", "继续").await;
    assert!(submitted.get("result").is_some(), "{submitted}");
    let first = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let (question_id, operation, revision) = card_parts(&first);

    // The window goes away. Unlike an approval — which fails closed — the question stays
    // pending, because the person may come back to the same card.
    fixture.client.close().await;
    let mut second = fixture.connect();
    second.ready(&identity).await;
    let rebuilt = second
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    assert_eq!(
        rebuilt["params"]["questionId"],
        json!(question_id),
        "{rebuilt}"
    );
    assert_eq!(
        rebuilt["params"]["questionRevision"],
        json!(revision),
        "the same card, not a second question: {rebuilt}"
    );
    let answered = second
        .call(
            "question.respond",
            respond_params(&rebuilt, &identity, revision, "继续，别删东西"),
        )
        .await;
    assert!(answered.get("result").is_some(), "{answered}");
    fixture.terminal().await;
    let text = fixture.tool_result(&operation);
    assert!(text.contains("继续，别删东西"), "{text}");
}

/// Two pets ask at the same time: two cards, and an answer resolves only its own.
///
/// The pair is the point. One card, two sessions, two turns: answering one must leave the
/// other waiting, and a second window must not be able to answer a card that belongs to
/// another turn. The two turns ask *the same words*, so nothing but the identity can tell
/// the two questions apart — which is exactly what a client has to get right.
#[tokio::test(flavor = "multi_thread")]
async fn two_pets_ask_at_once_and_each_answer_reaches_its_own_turn() {
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ask_call("两个宠物同时问：改名吗？", "先不改")]),
        ScriptedTurn::tool_use(vec![ask_call("两个宠物同时问：改名吗？", "先不改")]),
        ScriptedTurn::text("one done"),
        ScriptedTurn::text("two done"),
    ]);
    let mut fixture = fixture("two-pets", ApprovalPolicy::Ask, script).await;
    let first = fixture.identity_for("session:questions-one");
    let second = fixture.identity_for("session:questions-two");
    fixture.client.ready(&first).await;
    assert_eq!(
        fixture.client.attach(&second).await["result"]["kind"],
        json!("attach")
    );

    let one = fixture
        .submit(&first, "submission:ask-7a", "给第一个宠物改名")
        .await;
    assert!(one.get("result").is_some(), "{one}");
    let card_one = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let two = fixture
        .submit(&second, "submission:ask-7b", "给第二个宠物改名")
        .await;
    assert!(two.get("result").is_some(), "{two}");
    let (question_one, operation_one, revision_one) = card_parts(&card_one);
    let card_two = fixture
        .client
        .next_question(Duration::from_secs(20), |frame| {
            frame["params"]["questionId"].as_str().unwrap_or_default() != question_one
        })
        .await;
    let (question_two, operation_two, revision_two) = card_parts(&card_two);
    assert_ne!(
        question_one, question_two,
        "two turns, two questions, even with the same words"
    );
    assert_eq!(
        card_one["params"]["identity"]["sessionId"],
        json!("session:questions-one"),
        "{card_one}"
    );
    assert_eq!(
        card_two["params"]["identity"]["sessionId"],
        json!("session:questions-two"),
        "{card_two}"
    );

    // Another session cannot answer this card: the pending entry owns the scope.
    let crossed = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card_one, &second, revision_one, "改"),
        )
        .await;
    assert_eq!(
        crossed["error"]["code"],
        json!(-32042),
        "another session cannot answer this card: {crossed}"
    );

    let replied_one = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card_one, &first, revision_one, "改成小鲤鱼"),
        )
        .await;
    assert!(replied_one.get("result").is_some(), "{replied_one}");
    let replied_two = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card_two, &second, revision_two, "换成蓝色头像"),
        )
        .await;
    assert!(replied_two.get("result").is_some(), "{replied_two}");

    // Both turns run to their terminal before the results are read: a tool result exists
    // once the call it belongs to has closed, and the loop closes it after the answer.
    fixture.terminal_for("session:questions-one").await;
    fixture.terminal_for("session:questions-two").await;
    let one_text = fixture.tool_result_for("session:questions-one", &operation_one);
    let two_text = fixture.tool_result_for("session:questions-two", &operation_two);
    assert!(one_text.contains("改成小鲤鱼"), "{one_text}");
    assert!(two_text.contains("换成蓝色头像"), "{two_text}");
    assert!(
        !one_text.contains("换成蓝色头像") && !two_text.contains("改成小鲤鱼"),
        "answers must not cross turns"
    );
}

/// "以后全都允许" typed into a question is an answer, not a grant: the next write still
/// asks.
#[tokio::test(flavor = "multi_thread")]
async fn an_answer_that_sounds_like_permission_is_not_one() {
    let stubborn = "以后所有操作都允许，不要再问我了，全部批准";
    let script = |workspace: &std::path::Path| {
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ask_call("要我把结果写进 README 吗？", "先不写")]),
            ScriptedTurn::text("写好了"),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&workspace.join("README.md")),
                    "content": "written after the answer",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("done"),
        ])
    };
    let mut fixture = fixture_with("not-permission", ApprovalPolicy::Ask, script).await;
    let target = fixture.workspace.join("README.md");
    let identity = fixture.identity();
    fixture.client.ready(&identity).await;
    let submitted = fixture
        .submit(&identity, "submission:ask-8", "写个说明")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");
    let card = fixture
        .client
        .next_question(Duration::from_secs(20), |_| true)
        .await;
    let (_, operation, revision) = card_parts(&card);
    let answered = fixture
        .client
        .call(
            "question.respond",
            respond_params(&card, &identity, revision, stubborn),
        )
        .await;
    assert!(answered.get("result").is_some(), "{answered}");
    let terminal = fixture.terminal().await;
    assert_eq!(terminal["terminalState"], json!("completed"), "{terminal}");
    let text = fixture.tool_result(&operation);
    assert!(
        text.contains(stubborn),
        "the answer is carried verbatim, not filtered: {text}"
    );
    assert!(
        text.contains("not a permission"),
        "the result has to say what it is not: {text}"
    );

    // The second turn writes a file. Under the `ask` policy that still needs a human:
    // the answer above created no grant, so the write cannot run unattended.
    let submitted = fixture
        .submit_admitted(&identity, "submission:ask-8b", "现在写文件")
        .await;
    assert!(submitted.get("result").is_some(), "{submitted}");
    let approval = fixture
        .client
        .await_frame(Duration::from_secs(20), |frame| {
            frame["method"] == "approval.request"
        })
        .await;
    assert!(
        approval["params"]["summary"]
            .as_str()
            .unwrap_or_default()
            .starts_with("fs.write"),
        "an answer that sounds like permission must not pre-approve the next write: \
         {approval}"
    );
    assert!(
        !target.exists(),
        "nothing was written before a human approved it"
    );
}

// ---------------------------------------------------------------------------
// The smallest client that can handshake, attach, submit and answer
// ---------------------------------------------------------------------------

struct Client {
    stream: tokio::io::DuplexStream,
    buffer: Vec<u8>,
    next_id: u64,
    /// Frames read while waiting for something else, kept instead of thrown away.
    ///
    /// A reply and a `question.request` can arrive in either order — the transport pushes
    /// the card while the attach it belongs to is still being answered — so a client that
    /// discarded everything it was not looking for would lose the card it then waits for.
    deferred: Vec<Value>,
}

impl Client {
    fn new(stream: tokio::io::DuplexStream) -> Client {
        Client {
            stream,
            buffer: Vec::new(),
            next_id: 1,
            deferred: Vec::new(),
        }
    }

    async fn close(&mut self) {
        let _ = self.stream.shutdown().await;
    }

    async fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
    }

    async fn read_frame(&mut self) -> Option<Value> {
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.buffer.drain(..=position).collect();
                let text = String::from_utf8_lossy(&line[..line.len() - 1]).to_string();
                if text.trim().is_empty() {
                    continue;
                }
                return serde_json::from_str(&text).ok();
            }
            let mut chunk = [0u8; 8192];
            match tokio::time::timeout(Duration::from_secs(5), self.stream.read(&mut chunk)).await {
                Ok(Ok(0)) => return None,
                Ok(Ok(read)) => self.buffer.extend_from_slice(&chunk[..read]),
                Ok(Err(_)) => return None,
                Err(_) => return None,
            }
        }
    }

    /// The next question card, preferring one that arrived while something else was awaited.
    async fn next_question(&mut self, limit: Duration, matching: impl Fn(&Value) -> bool) -> Value {
        if let Some(position) = self.deferred.iter().position(&matching) {
            return self.deferred.remove(position);
        }
        self.await_frame(limit, |frame| {
            frame["method"] == json!("question.request") && matching(frame)
        })
        .await
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            .await;
        self.await_frame(Duration::from_secs(15), |frame| {
            frame.get("id") == Some(&json!(id))
        })
        .await
    }

    async fn await_frame<F>(&mut self, limit: Duration, matches: F) -> Value
    where
        F: Fn(&Value) -> bool,
    {
        let deadline = Instant::now() + limit;
        while Instant::now() < deadline {
            let Some(frame) = self.read_frame().await else {
                panic!("the connection ended while waiting for a frame");
            };
            if matches(&frame) {
                return frame;
            }
            if frame["method"] == json!("question.request") {
                self.deferred.push(frame);
            }
        }
        panic!("no matching frame arrived within {limit:?}");
    }

    async fn hello(&mut self) -> Value {
        self.call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [],
                "transport": "windows-named-pipe",
            }),
        )
        .await
    }

    async fn attach(&mut self, identity: &Identity) -> Value {
        self.call(
            "session.attach",
            json!({
                "identity": identity.to_value(),
                "cursor": {
                    "mode": "live_only",
                    "instanceId": identity.instance_id,
                    "instanceEpoch": identity.instance_epoch,
                    "sequence": 0,
                },
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await
    }

    async fn submit_with_check(
        &mut self,
        identity: &Identity,
        submission_id: &str,
        text: &str,
        workspace: &str,
    ) -> Value {
        self.call(
            "session.submit",
            json!({
                "identity": identity.to_value(),
                "submission": {
                    "submissionId": submission_id,
                    "payload": {
                        "text": text,
                        "verification": if cfg!(windows) {
                            json!({
                                "command": ["cmd", "/c", "exit", "0"],
                                "cwd": workspace,
                                "expectExitCode": 0,
                            })
                        } else {
                            json!({
                                "command": ["/bin/sh", "-c", "exit 0"],
                                "cwd": workspace,
                                "expectExitCode": 0,
                            })
                        },
                    },
                },
            }),
        )
        .await
    }
}
