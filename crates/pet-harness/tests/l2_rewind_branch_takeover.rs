//! A restore that arrives the instant a turn's terminal is published takes the branch.
//!
//! `rewind.restore` judged the `(session, branch)` claim by turn id alone and answered
//! `-32602 invalid_params` / `branch is busy` whenever the claim named a different turn.
//! A claim whose `turn_terminal` is already durable is the finishing task's leftover,
//! not a running turn (`RunningTurn::settled`, the same reading `start_turn` makes), and
//! "the turn just ended, the result is wrong, take it back" is the only moment rewind is
//! ever used at. The refusal therefore closed the exact window the feature exists for.
//!
//! The same call had a second, quieter failure: the duplicate check read *any* claim as
//! "this restore already ran", so a leftover could answer `duplicate: true` for work that
//! had never been done — the user believes the files came back, and they did not.
//!
//! The window cannot be reached from outside, so the test enters it from the inside: the
//! transport's `durable` hook is called by the loop right after the terminal is
//! published, and that is where the restore is asked for. What is asserted is not "it
//! stopped saying busy":
//!
//! * the restore reports a *new* turn and `duplicate: false`;
//! * that turn really runs to a terminal;
//! * the file really holds its old bytes again;
//! * a second identical call comes back `duplicate: true` instead of doing it twice;
//! * and a branch that genuinely has a running turn is still refused — the first
//!   assertion above is not passing because the check was deleted.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::{AcceptOutcome, Identity};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::{
    ApprovalFanoutReply, ApprovalFanoutRequest, Backend, DisplayFanout, Fanout, RpcCode, RpcFault,
};

const SESSION: &str = "session:takeover";
const BRANCH: &str = "branch:main";
/// One statement of intent per restore; the derived turn id is a function of it, which is
/// what makes the second call a duplicate of the first rather than a second restore.
const MUTATION: &str = "mutation:takeover";
const ORIGINAL: &[u8] = b"original A";
const WRITTEN: &[u8] = b"tool B";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-takeover-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:takeover",
        "instance:takeover",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

/// What the probe saw when it asked for the restore from inside the publication.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Attempt {
    Accepted { turn_id: String, duplicate: bool },
    Refused { code: String, message: String },
    Unreadable { message: String },
}

struct TerminalProbe {
    harness: Mutex<Option<Arc<Harness>>>,
    attempts: Mutex<Vec<Attempt>>,
    attempted: tokio::sync::Notify,
    revision: Mutex<Option<String>>,
    source_turn: Mutex<Option<String>>,
    /// The source turn's terminal payload. It is kept so a failing assertion can say
    /// *why* the turn ended the way it did instead of only that the file is unchanged.
    terminal: Mutex<Option<Value>>,
    note: PathBuf,
    /// What the file held at the instant the restore was asked for. The restore itself is
    /// a spawned turn that finishes in tens of milliseconds, so by the time the test reads
    /// the file the bytes are already back — the current content cannot prove the source
    /// turn wrote at all. This snapshot can.
    file_at_restore: Mutex<Option<Vec<u8>>>,
}

impl TerminalProbe {
    fn new(note: PathBuf) -> Arc<TerminalProbe> {
        Arc::new(TerminalProbe {
            harness: Mutex::new(None),
            attempts: Mutex::new(Vec::new()),
            attempted: tokio::sync::Notify::new(),
            revision: Mutex::new(None),
            source_turn: Mutex::new(None),
            terminal: Mutex::new(None),
            note,
            file_at_restore: Mutex::new(None),
        })
    }

    fn file_at_restore(&self) -> Option<Vec<u8>> {
        self.file_at_restore.lock().expect("probe file").clone()
    }

    fn attach(&self, harness: Arc<Harness>) {
        *self.harness.lock().expect("probe harness") = Some(harness);
    }

    fn attempts(&self) -> Vec<Attempt> {
        self.attempts.lock().expect("probe attempts").clone()
    }

    fn terminal(&self) -> String {
        match self.terminal.lock().expect("probe terminal").as_ref() {
            Some(payload) => payload.to_string(),
            None => "<no terminal seen>".to_string(),
        }
    }

    fn source_turn(&self) -> String {
        self.source_turn
            .lock()
            .expect("probe source turn")
            .clone()
            .expect("the probe named the turn it is undoing")
    }

    fn restore(&self, harness: &Harness, source: &str) -> Attempt {
        let identity = identity();
        let read = harness.rewind_read(&identity, source);
        let entries = match read {
            Ok(value) => value,
            Err(fault) => {
                return Attempt::Unreadable {
                    message: fault.message,
                }
            }
        };
        let revision = match entries["revision"].as_str() {
            Some(revision) => revision.to_string(),
            None => {
                return Attempt::Unreadable {
                    message: format!("rewind.read carried no revision: {entries}"),
                }
            }
        };
        *self.revision.lock().expect("probe revision") = Some(revision.clone());
        let params = json!({
            "sourceTurnId": source,
            "mutationId": MUTATION,
            "expectedRevision": revision,
        });
        match harness.rewind_restore(&identity, &params) {
            Ok(reply) => Attempt::Accepted {
                turn_id: reply["turnId"].as_str().unwrap_or_default().to_string(),
                duplicate: reply["duplicate"].as_bool().unwrap_or(true),
            },
            Err(RpcFault { code, message, .. }) => Attempt::Refused {
                code: format!("{code:?}"),
                message,
            },
        }
    }
}

impl Fanout for TerminalProbe {
    fn durable(&self, event: &EventEnvelope) {
        if event.category == Category::UserIntent
            && event
                .identity
                .turn_id
                .as_deref()
                .is_some_and(|id| id.starts_with("turn:rewind-"))
        {
            let harness = self.harness.lock().unwrap().clone().unwrap();
            let payload = json!({"intentKind":"steering","turnId":event.identity.turn_id,"text":"cannot steer a restore"});
            let id = "submission:rewind-steer";
            let scope = identity();
            let receipt = harness.accept(&scope, id, &payload, None).unwrap();
            assert_eq!(
                harness
                    .start_turn(&scope, receipt.receipt(), id, &payload)
                    .unwrap_err()
                    .code,
                RpcCode::NotAttached
            );
        }
        if event.category != Category::TurnTerminal {
            return;
        }
        if event
            .identity
            .turn_id
            .as_deref()
            .is_some_and(|id| id.starts_with("turn:rewind-"))
        {
            return;
        }
        *self.terminal.lock().expect("probe terminal") = Some(event.payload.clone());
        // Taken before the restore is asked for: this is the only moment the file still
        // shows what the source turn did.
        *self.file_at_restore.lock().expect("probe file") = std::fs::read(&self.note).ok();
        let harness = self
            .harness
            .lock()
            .expect("probe harness")
            .clone()
            .expect("the probe is attached before the turn starts");
        let source = event
            .identity
            .turn_id
            .clone()
            .unwrap_or_else(|| panic!("a terminal names its turn: {event:?}"));
        *self.source_turn.lock().expect("probe source turn") = Some(source.clone());
        // The instant the terminal is published: is the branch takeable?
        let attempt = self.restore(&harness, &source);
        self.attempts.lock().expect("probe attempts").push(attempt);
        self.attempted.notify_one();
    }

    fn display(&self, _update: DisplayFanout) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async move { panic!("the probe never asks for approval") })
    }
}

fn harness_with(root: &Path, note: &Path) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:takeover".to_string();
    config.instance_id = "instance:takeover".to_string();
    config.instance_epoch = 1;
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(note),
                "content": String::from_utf8_lossy(WRITTEN),
            }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("wrote the note"),
        ScriptedTurn::text("unused"),
    ]);
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(ScriptedProvider::new(script))),
    )
}

async fn wait_until_idle(harness: &Harness) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        if harness.running_turn(SESSION, BRANCH).is_none() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    panic!(
        "the branch still claims a running turn: {:?}",
        harness.running_turn(SESSION, BRANCH)
    );
}

/// Submit one turn and return the id the harness gave it.
fn submit(harness: &Harness, submission: &str, text: &str) -> String {
    let identity = identity();
    let payload = json!({ "text": text });
    let receipt = match harness.accept(&identity, submission, &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, submission, &payload)
        .expect("the turn starts")
        .expect("the harness names the turn it started")
}

#[tokio::test(flavor = "multi_thread")]
async fn a_restore_made_when_the_terminal_is_published_takes_the_branch() {
    let root = temp_root("settled");
    let note = root.join("workspace").join("note.txt");
    std::fs::write(&note, ORIGINAL).expect("the note starts at its original bytes");
    let harness = harness_with(&root, &note);
    let probe = TerminalProbe::new(note.clone());
    probe.attach(Arc::clone(&harness));
    harness.attach_fanout(probe.clone());

    let source_turn = submit(&harness, "submission:takeover-1", "write the note");

    tokio::time::timeout(Duration::from_secs(20), probe.attempted.notified())
        .await
        .expect("the source terminal callback attempted the restore");
    // The bytes may already be back — the restore finishes in tens of milliseconds —
    // so "the turn really wrote" is answered by the snapshot taken at the window itself.
    assert_eq!(
        probe.file_at_restore().as_deref(),
        Some(WRITTEN),
        "the turn under test really wrote the file before the restore was asked for; its \
         terminal was {}",
        probe.terminal()
    );
    let attempts = probe.attempts();
    assert_eq!(
        attempts.len(),
        1,
        "the probe made exactly one attempt: {attempts:?}"
    );
    let restore_turn = match &attempts[0] {
        Attempt::Accepted { turn_id, duplicate } => {
            assert!(
                !*duplicate,
                "a restore asked for in that window is work not yet done; it was answered \
                 as a duplicate — the files would never come back"
            );
            assert!(
                turn_id.starts_with("turn:"),
                "the harness names the turn it started: {turn_id}"
            );
            assert_ne!(
                turn_id, &source_turn,
                "the restore became a new turn, not the turn it is undoing"
            );
            turn_id.clone()
        }
        other => panic!(
            "a restore asked for the instant the terminal was published must take the \
             branch; it was {other:?} — that is the window where the branch was still \
             claimed by the turn whose terminal every client had already seen"
        ),
    };

    wait_until_idle(&harness).await;
    assert_eq!(
        std::fs::read(&note).expect("the note is readable"),
        ORIGINAL,
        "the restore ({restore_turn}) really put the old bytes back, not just accepted the \
         request"
    );

    // The same statement again is the same turn: no second restore, no second write.
    let again = probe.restore(&harness, &probe.source_turn());
    match again {
        Attempt::Accepted { turn_id, duplicate } => {
            assert!(
                duplicate,
                "repeating the same restore is a duplicate: {turn_id}"
            );
            assert_eq!(
                turn_id, restore_turn,
                "a duplicate names the turn it repeats"
            );
        }
        other => panic!("repeating the same restore must be a duplicate, not {other:?}"),
    }
    assert_eq!(
        std::fs::read(&note).expect("the note is readable"),
        ORIGINAL,
        "the duplicate did not run the restore a second time"
    );
}

/// Negative control: a branch that really has a running turn still refuses the restore,
/// and says *which* turn holds it instead of a bare "busy". Without this the test above
/// would also pass if the branch check had simply been deleted.
#[tokio::test(flavor = "multi_thread")]
async fn a_restore_is_refused_while_the_turn_really_runs() {
    let root = temp_root("running");
    let note = root.join("workspace").join("note.txt");
    std::fs::write(&note, ORIGINAL).expect("the note starts at its original bytes");
    let harness = harness_with(&root, &note);

    let identity = identity();
    let source_turn = submit(&harness, "submission:busy-1", "write the note");

    // The revision is checked before the branch, so the refusal only becomes the branch's
    // once the entries are readable. Ask for the *current* revision each time rather than
    // a placeholder: a stale one answers "revision changed" and would hide the window.
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut refusal = None;
    while Instant::now() < deadline {
        if harness.running_turn(SESSION, BRANCH).is_none() {
            tokio::time::sleep(Duration::from_millis(5)).await;
            continue;
        }
        let Ok(read) = harness.rewind_read(&identity, &source_turn) else {
            tokio::time::sleep(Duration::from_millis(5)).await;
            continue;
        };
        let Some(revision) = read["revision"].as_str() else {
            tokio::time::sleep(Duration::from_millis(5)).await;
            continue;
        };
        let params = json!({
            "sourceTurnId": source_turn,
            "mutationId": MUTATION,
            "expectedRevision": revision,
        });
        match harness.rewind_restore(&identity, &params) {
            Err(fault) => {
                refusal = Some(fault);
                break;
            }
            // A turn that is still running must never hand the branch over; if it did,
            // there is nothing to wait for and the negative control has failed.
            Ok(reply) => panic!("a restore was accepted while the turn was still running: {reply}"),
        }
    }
    let fault = refusal.expect("a running turn refuses the restore");

    match fault.code {
        RpcCode::ProtocolViolation => {
            assert!(
                fault.message.contains("already running")
                    || fault.message.contains("not proven stopped"),
                "the refusal says what holds the branch: {}",
                fault.message
            );
            let names_the_turn = fault
                .data
                .as_ref()
                .and_then(|data| data.get("runningTurnId"))
                .is_some();
            assert!(
                names_the_turn,
                "the refusal names the running turn: {:?}",
                fault.data
            );
        }
        RpcCode::InvalidParams => panic!(
            "a running turn must not be reported as a malformed request: {}",
            fault.message
        ),
        other => panic!("unexpected refusal code {other:?}: {}", fault.message),
    }
    wait_until_idle(&harness).await;
}
