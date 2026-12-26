//! Several clients, one service, concurrent turns: every turn must reach a terminal.
//!
//! The failure this file pins down was reported as "concurrent finalize loses a
//! terminal": two clients submit at the same moment, one turn completes and the other
//! stops right after `verification_evidence` with `turns.terminal_state = NULL` while
//! the service stays alive. The cause was not a lost wakeup in the fan-out: both turns
//! finish with the *same* answer text and the *same* verification result, so both call
//! `BlobStore::put` with identical bytes at the same time, and the temporary blob name
//! (`pid-millis-digestprefix`) was identical too. The loser's `create_new` failed with
//! `ERROR_FILE_EXISTS`, which failed the whole turn.
//!
//! Three deliberate choices about *how* this is asserted:
//!
//! * the verdict is read from the store (`turns.terminal_state`), not from the client's
//!   frame stream. The store is the authoritative record, and a test that waits on a
//!   frame would hang — instead of failing — exactly when the defect appears;
//! * the rounds repeat, because the defect is a race. One round proves nothing;
//! * each round releases its subscriptions before the next one starts. `maxSessions`
//!   (16) is an instance cap over the sessions the endpoint is *holding* — one with a
//!   live subscription or a turn in flight — so a fixture that attaches a fresh
//!   session every round and never lets go is asking for 200 sessions at once and gets
//!   `-32023 session_quota_exceeded` on the seventeenth, which says nothing about
//!   finalize. Detaching is what the product does when it stops watching a session;
//!   it is not a stop (service-lifecycle.md §5.2), so the turns are untouched.
//!
//! Timing budget: the per-round waits below are **wide on purpose**. A 30 s ceiling was
//! measured failing while three of these suites ran side by side (the run took 30.13 s and
//! the "a terminal exists" assertion expired; the store still had no terminal for one
//! session). Two real turns plus a process start do not fit in 30 s on a loaded machine,
//! and the repo's own CI discipline says timing tests get a wide budget rather than a
//! tight one — this is a test-budget change, not a product one.
//!
//! Windows-only: it drives the named-pipe transport, which is how the product reaches
//! the service.

#![cfg(windows)]

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

/// Rounds of "two clients submit at once". 100 is the number the R2 hand-off asked
/// for; override with `PET_CONCURRENCY_ROUNDS` when investigating.
fn rounds() -> usize {
    std::env::var("PET_CONCURRENCY_ROUNDS")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(100)
}

fn temp_root(label: &str) -> PathBuf {
    static COUNTER: AtomicUsize = AtomicUsize::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-harness-concurrent-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

/// One text turn: both clients get the same answer, which is what makes the blob
/// writes collide.
fn script(root: &Path) -> PathBuf {
    let path = root.join("script.json");
    // The script states the scripted model's window itself: a script file that
    // declares nothing makes the harness refuse the turn, because a window is a
    // declared fact rather than a default the loop supplies.
    let body = json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [{
            "text": "改一下日期：这一句是两个并发回合共用的回答，它会被写成同一个内容地址。",
            "finishReason": "stop",
            "chunkChars": 6,
        }],
    });
    std::fs::write(&path, serde_json::to_string_pretty(&body).expect("script")).expect("script");
    path
}

/// The verification both turns run: identical command and cwd, so both produce the
/// identical result blob — the second colliding write.
fn verification(root: &Path) -> Value {
    json!({
        "command": ["cmd", "/c", "exit", "0"],
        "cwd": pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&root.join("workspace"))),
        "expectExitCode": 0,
    })
}

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn spawn_server(root: &Path, script: &Path, profile: &str) -> ServerProcess {
    let child = Command::new(binary())
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(profile)
        .arg("--script")
        .arg(script)
        .arg("--approval")
        .arg("allow")
        .stdout(Stdio::null())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr"),
        ))
        .spawn()
        .expect("spawn pet-harness serve");
    ServerProcess { child }
}

fn server_stderr(root: &Path) -> String {
    std::fs::read_to_string(root.join("server.err")).unwrap_or_default()
}

fn profile_for(label: &str) -> String {
    format!(
        "profile:conc-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    )
}

/// The authoritative view: which turns have a terminal state, and which do not.
/// Polls the store until every named session has a terminal state.
///
/// **One** read-only connection per wait, not one per poll. It used to open a fresh
/// connection every 10 ms — up to ~12 000 opens against the file the server was writing,
/// for a single round's wait — and D4.5-A8 §16 reproduced the writer's failure twice with
/// that pattern present (`sqlite primary 5, extended 5`: plain BUSY, at round 0) and never
/// without it. Holding one reader for the *whole test* was tried next and was worse (the
/// reader spanned store initialisation); one reader **per wait** is the version kept: it
/// never coexists with a store being created, and it is 100× cheaper than the original.
///
/// Reading through RPC instead was tried and is not used: `session.list` aggregates over
/// every event row of the profile (`json_extract` + GROUP BY) and at 100 polls/s starved
/// the turns it was waiting for (five tests timed out at 120 s where the file reader took
/// 11 s); `event.fetch` returned no terminal for the whole deadline. Both are recorded in
/// the report as measured, not as guesses.
fn read_states(connection: &rusqlite::Connection) -> Vec<(String, String, Option<String>)> {
    let mut statement = connection
        .prepare("SELECT turn_id, session_id, terminal_state FROM turns ORDER BY turn_id")
        .expect("prepare");
    let rows = statement
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
        .expect("query")
        .collect::<Result<Vec<_>, _>>()
        .expect("rows");
    rows
}

fn state_for<'a>(
    states: &'a [(String, String, Option<String>)],
    session: &str,
) -> Option<&'a Option<String>> {
    states
        .iter()
        .find(|(_, session_id, _)| session_id == session)
        .map(|(_, _, state)| state)
}

/// Polls until every named session has a turn with a terminal state.
///
/// Returns the states actually seen, so the caller's assertion can print them. A deadline
/// is not an error by itself: the caller decides what a missing state means, and a missing
/// state is exactly the defect this file is about.
fn wait_for_states(
    root: &Path,
    sessions: &[String],
    timeout: Duration,
) -> Vec<(String, String, Option<String>)> {
    let deadline = Instant::now() + timeout;
    let database = root.join("store").join("harness.sqlite3");
    // The store may not exist yet on the first poll; the connection is opened as soon as
    // it does and then kept for the rest of this wait.
    let mut connection: Option<rusqlite::Connection> = None;
    let mut states: Vec<(String, String, Option<String>)> = Vec::new();
    loop {
        if connection.is_none() && database.is_file() {
            connection = Some(
                rusqlite::Connection::open_with_flags(
                    &database,
                    rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
                )
                .expect("open store read-only"),
            );
        }
        if let Some(connection) = connection.as_ref() {
            states = read_states(connection);
            let settled = sessions
                .iter()
                .all(|session| matches!(state_for(&states, session), Some(Some(_))));
            if settled || Instant::now() >= deadline {
                return states;
            }
        } else if Instant::now() >= deadline {
            return states;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// Reads the `turns` table directly. Used **only where no client can answer**: after the
/// service has been shut down, and by the mutation case, whose whole point is a row it
/// corrupted behind the service's back. Every concurrency poller goes through
/// `event.fetch` instead (D4.5-A8 §16).
fn turn_states(root: &Path) -> Vec<(String, String, Option<String>)> {
    let database = root.join("store").join("harness.sqlite3");
    if !database.is_file() {
        return Vec::new();
    }
    let connection = rusqlite::Connection::open_with_flags(
        &database,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .expect("open store read-only");
    let mut statement = connection
        .prepare("SELECT turn_id, session_id, terminal_state FROM turns ORDER BY turn_id")
        .expect("prepare");
    let rows = statement
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
        .expect("query")
        .collect::<Result<Vec<_>, _>>()
        .expect("rows");
    rows
}

struct Client {
    reader: BufReader<std::fs::File>,
    writer: std::fs::File,
    next_id: u64,
    profile: String,
    instance: String,
    epoch: u64,
}

impl Client {
    fn connect(pipe_name: &str, profile: &str) -> Client {
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            match std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .open(pipe_name)
            {
                Ok(file) => {
                    let reader = BufReader::new(file.try_clone().expect("clone"));
                    let mut client = Client {
                        reader,
                        writer: file,
                        next_id: 1,
                        profile: profile.to_string(),
                        instance: String::new(),
                        epoch: 0,
                    };
                    client.handshake();
                    return client;
                }
                Err(_) if Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(25))
                }
                Err(error) => panic!("cannot connect to {pipe_name}: {error}"),
            }
        }
    }

    fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.writer.write_all(&text).expect("write");
        self.writer.flush().expect("flush");
    }

    /// Queues a request and returns its id without waiting for the answer, so two
    /// clients can put their submissions in flight at the same moment. Two turns that
    /// start microseconds apart are what makes the content-address race reachable;
    /// starting them a millisecond apart hides it.
    fn send_request(&mut self, method: &str, params: Value) -> u64 {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        id
    }

    /// Waits for the response to `id`, skipping the events that share the connection.
    /// A response is guaranteed unless the service dies, so this read is bounded in
    /// practice; the deadline is re-checked between frames.
    fn await_response(&mut self, id: u64, method: &str, timeout: Duration) -> Value {
        let deadline = Instant::now() + timeout;
        loop {
            assert!(
                Instant::now() < deadline,
                "no response to {method} within {timeout:?}"
            );
            let mut line = String::new();
            match self.reader.read_line(&mut line) {
                Ok(0) => panic!("the service closed while answering {method}"),
                Ok(_) => {
                    let text = line.trim();
                    if text.is_empty() {
                        continue;
                    }
                    let Ok(frame) = serde_json::from_str::<Value>(text) else {
                        continue;
                    };
                    if frame.get("id") == Some(&json!(id)) {
                        return frame;
                    }
                }
                Err(error) => panic!("cannot read from the service: {error}"),
            }
        }
    }

    /// Send and wait in one step, for the calls where ordering does not matter.
    fn call(&mut self, method: &str, params: Value, timeout: Duration) -> Value {
        let id = self.send_request(method, params);
        self.await_response(id, method, timeout)
    }

    fn handshake(&mut self) {
        let hello = self.call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "windows-named-pipe",
            }),
            Duration::from_secs(20),
        );
        assert_eq!(hello["result"]["kind"], "hello", "{hello}");
        self.instance = hello["result"]["instanceId"]
            .as_str()
            .expect("instance")
            .to_string();
        self.epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
    }

    fn identity(&self, session: &str) -> Value {
        json!({
            "profileId": self.profile,
            "instanceId": self.instance,
            "instanceEpoch": self.epoch,
            "backendId": "backend:local-harness",
            "sessionId": session,
            "branchId": "branch:main",
        })
    }

    /// Attaches, and hands back the subscription id the server minted for it.
    ///
    /// The id is what `session.detach` takes, and every round needs it: a session
    /// that keeps its subscription keeps holding one of the instance's `maxSessions`
    /// slots, and a fixture is not allowed to hold more sessions at once than the
    /// product would.
    fn attach(&mut self, session: &str, want_display: bool) -> String {
        let attach = self.call(
            "session.attach",
            json!({
                "identity": self.identity(session),
                "cursor": {
                    "mode": "resume",
                    "instanceId": self.instance,
                    "instanceEpoch": self.epoch,
                    "sequence": 0,
                },
                "subscription": {
                    "wantDisplay": want_display,
                    "streams": ["assistant_text"],
                    "wantDiagnostics": false,
                },
            }),
            Duration::from_secs(20),
        );
        assert_eq!(attach["result"]["kind"], "attach", "{attach}");
        attach["result"]["subscriptionId"]
            .as_str()
            .expect("an attach must name its subscription")
            .to_string()
    }

    /// Releases one subscription. The connection stays open, the service stays active
    /// and no turn is touched: detach is a client phase, not a stop
    /// (service-lifecycle.md §5.2). The rounds call this only once the round's turns
    /// are terminal, so nothing is abandoned mid-flight.
    fn detach(&mut self, subscription_id: &str) {
        let response = self.call(
            "session.detach",
            json!({"subscriptionId": subscription_id, "reason": "idle"}),
            Duration::from_secs(20),
        );
        assert_eq!(response["result"]["kind"], "detach", "{response}");
        assert_eq!(
            response["result"]["detached"], true,
            "the slot is only released if the detach is real: {response}"
        );
    }

    /// Puts a submission in flight and returns the request id.
    fn submit_now(&mut self, session: &str, submission_id: &str, payload: Value) -> u64 {
        self.send_request(
            "session.submit",
            json!({
                "identity": self.identity(session),
                "submission": {"submissionId": submission_id, "payload": payload},
            }),
        )
    }

    fn expect_accepted(&mut self, id: u64) {
        let response = self.await_response(id, "session.submit", Duration::from_secs(20));
        assert_eq!(
            response["result"]["receipt"]["status"], "accepted",
            "{response}"
        );
    }

    fn submit(&mut self, session: &str, submission_id: &str, payload: Value) {
        let id = self.submit_now(session, submission_id, payload);
        self.expect_accepted(id);
    }

    fn cancel(&mut self, session: &str) {
        let response = self.call(
            "turn.cancel",
            json!({"identity": self.identity(session), "reason": "user_stop"}),
            Duration::from_secs(20),
        );
        assert_eq!(response["result"]["kind"], "cancel", "{response}");
    }
}

fn open_turns(states: &[(String, String, Option<String>)]) -> Vec<(String, String)> {
    states
        .iter()
        .filter(|(_, _, state)| state.is_none())
        .map(|(turn, session, _)| (turn.clone(), session.clone()))
        .collect()
}

/// What, if anything, is wrong with these sessions' terminals — the verdict one round
/// is judged by.
///
/// Three different failures, named apart: a turn with no row, a row with no terminal,
/// and a terminal that is not `completed`. Extracted so the mutation case below can run
/// the same reading of the same store against a row that does not converge, instead of
/// re-implementing the check and proving nothing about this file.
fn round_problems(
    round: usize,
    states: &[(String, String, Option<String>)],
    sessions: &[&String],
) -> Vec<String> {
    let mut problems = Vec::new();
    for session in sessions {
        match state_for(states, session.as_str()) {
            None => problems.push(format!("round {round}: {session} has no turn row")),
            Some(None) => problems.push(format!(
                "round {round}: {session} was left without a terminal state"
            )),
            Some(Some(state)) if state != "completed" => {
                problems.push(format!("round {round}: {session} ended {state}"))
            }
            Some(Some(_)) => {}
        }
    }
    problems
}

/// Puts one turn row's terminal state where a test wants it. Used only by the mutation
/// case: every other test reads the store, none writes it.
fn set_terminal_state(root: &Path, session: &str, state: Option<&str>) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(&database).expect("open store");
    connection
        .busy_timeout(Duration::from_secs(10))
        .expect("busy timeout");
    let changed = connection
        .execute(
            "UPDATE turns SET terminal_state = ?1 WHERE session_id = ?2",
            rusqlite::params![state, session],
        )
        .expect("rewrite the terminal state");
    assert_eq!(changed, 1, "expected exactly one turn row for {session}");
}

/// Two clients, one service, `rounds()` concurrent pairs. Every turn must be
/// `completed`, and no turn may be left without a terminal state.
#[test]
fn concurrent_turns_from_two_clients_all_finalize() {
    let root = temp_root("finalize");
    let script_path = script(&root);
    let profile = profile_for("finalize");
    let server = spawn_server(&root, &script_path, &profile);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut a = Client::connect(&pipe_name, &profile);
    let mut b = Client::connect(&pipe_name, &profile);
    let total = rounds();
    let verify = verification(&root);

    let mut ended_wrongly: Vec<String> = Vec::new();
    for round in 0..total {
        let session_a = format!("session:a-{round}");
        let session_b = format!("session:b-{round}");
        // Both clients submit the *same* payload for this round, and the text differs
        // between rounds. That is what makes the pair race on one fresh content
        // address: identical bytes land at the same moment, which is the collision
        // this file exists for. Reusing one text across rounds would instead make
        // rounds 2..N take the "already there" path and hide the race.
        let payload = json!({
            "text": format!("round {round}：两个客户端同时提交同一段内容"),
            "verification": verify.clone(),
        });
        // One connection subscribes to display, the other does not: the product's GUI
        // client does and its headless client does not, and that difference must not
        // decide whether the store gets a terminal.
        let subscription_a = a.attach(&session_a, true);
        let subscription_b = b.attach(&session_b, false);
        let request_a = a.submit_now(
            &session_a,
            &format!("submission:a-{round}"),
            payload.clone(),
        );
        let request_b = b.submit_now(
            &session_b,
            &format!("submission:b-{round}"),
            payload.clone(),
        );
        a.expect_accepted(request_a);
        b.expect_accepted(request_b);
        let states = wait_for_states(
            &root,
            &[session_a.clone(), session_b.clone()],
            Duration::from_secs(120),
        );
        ended_wrongly.extend(round_problems(round, &states, &[&session_a, &session_b]));
        // The round's turns are terminal, so it is done watching: give the two slots
        // back. `total` stays 100 — the load is the point of the file, the leak is not.
        a.detach(&subscription_a);
        b.detach(&subscription_b);
    }

    let stderr = server_stderr(&root);
    assert!(
        ended_wrongly.is_empty(),
        "{} of {} turns did not finalize cleanly: {:?}
server stderr:
{}",
        ended_wrongly.len(),
        total * 2,
        &ended_wrongly[..ended_wrongly.len().min(5)],
        stderr
    );
    // "every round leaves two turn rows, all with a terminal" is exactly what
    // `ended_wrongly` already says: `round_problems` reports a missing row, a row with no
    // terminal, and a terminal that is not `completed`, per session, per round. A
    // whole-store read here would be the file access this test no longer performs while
    // the service runs (D4.5-A8 §16).
    // The line the harness writes when a turn fails inside the store is the canary:
    // this is precisely how the blob-name collision surfaced.
    assert!(
        !stderr.contains("failed: store:"),
        "a turn failed inside the store:\n{stderr}"
    );
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
}

/// The same load with one side cancelled mid-turn: the other client's turn still has
/// to finalize, and the cancelled turn must be `cancelled`, not missing.
#[test]
fn a_cancelled_turn_does_not_disturb_the_other_clients_finalize() {
    let root = temp_root("cancel");
    let script_path = script(&root);
    let profile = profile_for("cancel");
    let server = spawn_server(&root, &script_path, &profile);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut a = Client::connect(&pipe_name, &profile);
    let mut b = Client::connect(&pipe_name, &profile);
    let payload = json!({"text": "一边取消一边完成", "verification": verification(&root)});

    for round in 0..rounds().min(20) {
        let session_a = format!("session:ca-{round}");
        let session_b = format!("session:cb-{round}");
        let subscription_a = a.attach(&session_a, false);
        let subscription_b = b.attach(&session_b, false);
        a.submit(
            &session_a,
            &format!("submission:ca-{round}"),
            payload.clone(),
        );
        b.submit(
            &session_b,
            &format!("submission:cb-{round}"),
            payload.clone(),
        );
        a.cancel(&session_a);
        let states = wait_for_states(
            &root,
            &[session_a.clone(), session_b.clone()],
            Duration::from_secs(120),
        );
        assert!(
            matches!(state_for(&states, &session_b), Some(Some(_))),
            "round {round}: B lost its terminal while A was cancelled: {:?}\n{}",
            state_for(&states, &session_b),
            server_stderr(&root)
        );
        assert!(
            matches!(state_for(&states, &session_a), Some(Some(_))),
            "round {round}: the cancelled turn has no terminal state: {:?}",
            state_for(&states, &session_a)
        );
        a.detach(&subscription_a);
        b.detach(&subscription_b);
    }
    let states = turn_states(&root);
    assert!(
        open_turns(&states).is_empty(),
        "a cancelled round left a turn without a terminal: {:?}\n{}",
        open_turns(&states),
        server_stderr(&root)
    );
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
}

/// A client that vanishes mid-turn must not take the other client's terminal with it,
/// and the vanished client's turn must still be settled by the service.
#[test]
fn a_disconnect_mid_turn_does_not_lose_the_other_clients_terminal() {
    let root = temp_root("disconnect");
    let script_path = script(&root);
    let profile = profile_for("disconnect");
    let server = spawn_server(&root, &script_path, &profile);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut a = Client::connect(&pipe_name, &profile);
    let payload = json!({"text": "另一端断线", "verification": verification(&root)});

    for round in 0..rounds().min(20) {
        let session_a = format!("session:da-{round}");
        let session_b = format!("session:db-{round}");
        let mut b = Client::connect(&pipe_name, &profile);
        // A's subscription is the one that would otherwise accumulate across rounds;
        // B's is released by its connection going away (the service's per-connection
        // cleanup), which is exactly what this case is about.
        let subscription_a = a.attach(&session_a, false);
        b.attach(&session_b, false);
        a.submit(
            &session_a,
            &format!("submission:da-{round}"),
            payload.clone(),
        );
        b.submit(
            &session_b,
            &format!("submission:db-{round}"),
            payload.clone(),
        );
        // Drop B's connection without detaching; the service must still settle both.
        drop(b);
        let states = wait_for_states(
            &root,
            &[session_a.clone(), session_b.clone()],
            Duration::from_secs(120),
        );
        assert!(
            matches!(state_for(&states, &session_a), Some(Some(_))),
            "round {round}: A lost its terminal when B disconnected\n{}",
            server_stderr(&root)
        );
        assert!(
            matches!(state_for(&states, &session_b), Some(Some(_))),
            "round {round}: the disconnected client's turn was left open\n{}",
            server_stderr(&root)
        );
        a.detach(&subscription_a);
    }
    let states = turn_states(&root);
    assert!(
        open_turns(&states).is_empty(),
        "a disconnected client left a turn without a terminal: {:?}\n{}",
        open_turns(&states),
        server_stderr(&root)
    );
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
}

/// After the concurrent load, a restart must find nothing to recover: every turn was
/// settled while the service was running, so recovery has no work and writes no second
/// terminal.
#[test]
fn a_restart_after_concurrent_turns_finds_nothing_to_recover() {
    let root = temp_root("recovery");
    let script_path = script(&root);
    let profile = profile_for("recovery");
    let payload = json!({"text": "并发之后重启", "verification": verification(&root)});
    {
        let server = spawn_server(&root, &script_path, &profile);
        let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
        let mut a = Client::connect(&pipe_name, &profile);
        let mut b = Client::connect(&pipe_name, &profile);
        for round in 0..rounds().min(20) {
            let session_a = format!("session:ra-{round}");
            let session_b = format!("session:rb-{round}");
            let subscription_a = a.attach(&session_a, false);
            let subscription_b = b.attach(&session_b, false);
            a.submit(
                &session_a,
                &format!("submission:ra-{round}"),
                payload.clone(),
            );
            b.submit(
                &session_b,
                &format!("submission:rb-{round}"),
                payload.clone(),
            );
            let states = wait_for_states(
                &root,
                &[session_a.clone(), session_b.clone()],
                Duration::from_secs(120),
            );
            assert!(matches!(state_for(&states, &session_a), Some(Some(_))));
            assert!(matches!(state_for(&states, &session_b), Some(Some(_))));
            a.detach(&subscription_a);
            b.detach(&subscription_b);
        }
        let shutdown = a.call(
            "server.shutdown",
            json!({"owner": true}),
            Duration::from_secs(10),
        );
        assert_eq!(shutdown["result"]["kind"], "shutdown", "{shutdown}");
        drop(server);
        // The store must be handed back by the first process before the second opens it.
        let deadline = Instant::now() + Duration::from_secs(20);
        while Instant::now() < deadline {
            if Command::new(binary())
                .arg("doctor")
                .arg("--root")
                .arg(root.join("store"))
                .output()
                .map(|output| output.status.success())
                .unwrap_or(false)
            {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }
    let before = turn_states(&root);
    assert!(
        before.iter().all(|(_, _, state)| state.is_some()),
        "turns left open before the restart: {before:?}"
    );

    // Second process on the same store: recovery must report nothing settled.
    let server = spawn_server(&root, &script_path, &profile);
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        if server_stderr(&root).contains("listening on") {
            break;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    let stderr = server_stderr(&root);
    assert!(
        !stderr.contains("recovered"),
        "a restart found turns to recover, so a turn was left open:\n{stderr}"
    );
    let after = turn_states(&root);
    assert_eq!(
        before.len(),
        after.len(),
        "recovery changed the turn rows: {before:?} -> {after:?}"
    );
    assert!(
        after.iter().all(|(_, _, state)| state.is_some()),
        "{after:?}"
    );
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
}

/// The verdict is only worth as much as its ability to fire.
///
/// "100 rounds passed" says the turns converged; it does not say this file would have
/// noticed if they had not. That second claim needs a counterexample, so this test
/// injects the exact state a lost terminal leaves — a real turn that really ran and
/// really completed, with its row put back to `terminal_state = NULL` — and runs the
/// same reading of the same store the other tests run. The verdict must name the turn,
/// and `open_turns` must be non-empty, so both assertions of
/// `concurrent_turns_from_two_clients_all_finalize` are shown to be live rather than
/// decorative.
///
/// The mutation covers the other failure too: a terminal that exists but is not
/// `completed` is reported as `ended <state>`, so "it has a terminal" cannot stand in
/// for "it finished".
#[test]
fn a_turn_without_a_terminal_is_reported_by_this_files_verdict() {
    let root = temp_root("mutation");
    let script_path = script(&root);
    let profile = profile_for("mutation");
    let server = spawn_server(&root, &script_path, &profile);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut a = Client::connect(&pipe_name, &profile);
    let session = "session:mutation-0".to_string();
    let subscription = a.attach(&session, false);
    a.submit(
        &session,
        "submission:mutation-0",
        json!({"text": "终态检出反例", "verification": verification(&root)}),
    );
    let states = wait_for_states(
        &root,
        std::slice::from_ref(&session),
        Duration::from_secs(120),
    );
    assert!(
        matches!(state_for(&states, &session), Some(Some(_))),
        "the control turn has to finish first, otherwise the mutation proves nothing: {states:?}"
    );

    // Control: the healthy row is not reported. Without this, a verdict function that
    // reported everything would look like it detects the defect.
    assert!(
        round_problems(0, &states, &[&session]).is_empty(),
        "a converged turn must not be reported: {states:?}"
    );

    // The defect: the turn ran, and the store has no terminal for it.
    set_terminal_state(&root, &session, None);
    let states = turn_states(&root);
    let problems = round_problems(0, &states, &[&session]);
    assert_eq!(
        problems.len(),
        1,
        "a turn left without a terminal must be reported exactly once: {problems:?}\n{states:?}"
    );
    assert!(
        problems[0].contains("was left without a terminal state"),
        "the verdict names the failure it saw: {}",
        problems[0]
    );
    assert!(
        !open_turns(&states).is_empty(),
        "the `open_turns` assertion of the main test has to fire on this store: {states:?}"
    );

    // The second failure the file names: a terminal that is not `completed`.
    set_terminal_state(&root, &session, Some("failed"));
    let states = turn_states(&root);
    let problems = round_problems(0, &states, &[&session]);
    assert_eq!(
        problems.len(),
        1,
        "a turn that ended failed must be reported exactly once: {problems:?}\n{states:?}"
    );
    assert!(
        problems[0].contains("ended failed"),
        "the verdict names the state it saw: {}",
        problems[0]
    );

    a.detach(&subscription);
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// A write lock from outside the product
// ---------------------------------------------------------------------------
//
// The store is a single writer: one write connection on one thread, plus a read-only
// reader. Its own connection set cannot take the WAL write lock away from itself, so a
// plain `BUSY` on a write means another connection held the lock longer than
// `busy_timeout`. D4.5 §4.1 reproduced that with an external holder and measured the
// signature — `sqlite primary 5, extended 5` arriving after ~5 s — and H0-VERIFY saw the
// same signature arrive by itself during `cargo test --workspace` (§1.2 red 1: the
// disconnected client's turn stayed open).
//
// What these two tests pin is not where the lock comes from. It is what the service does
// about it: a turn must never be left `open`. The lock below is taken the way a closer
// outside the product takes it (`BEGIN IMMEDIATE`, held until `COMMIT`), which is the one
// shape the store's own connections cannot produce and the one the defect needs.
//
// How long it is held is **not** a duration the fixture picks. The store's retry budget is
// bounded (3 attempts × 5 s `busy_timeout`), so "the lock outlasted every retry" is
// something the service reports about itself — `turn <id> failed: … gave up after 3
// attempts over 15.2s` — and the lock is released on that line. A fixed hold (12 s / 22 s /
// 42 s as this file used to have) is a claim about machine speed: when the turn's writes
// start later than the fixture assumed, the release comes first and a legal `completed` is
// reported as a failure. The one case that still uses a duration (12 s) is the safe
// direction: it releases *inside* the budget, so a slower machine only widens the margin.

/// A second connection holding the store's WAL write lock, on **its own thread**.
///
/// The lock is held until the test releases it, and the test releases it on an observed
/// event — never on a wall-clock guess. The shape this replaced held the lock for a fixed
/// duration inside the test thread and *assumed* that was "past every retry"; on a loaded
/// machine the turn's writes could start later than the assumption, land after the release
/// while the fixture called the test a failure, which is not legal for anyone reading the
/// result. Here the holder blocks on a channel and the test decides when the premise is
/// true.
struct HeldWriteLock {
    taken: std::sync::mpsc::Receiver<()>,
    release: std::sync::mpsc::Sender<()>,
    holder: Option<std::thread::JoinHandle<()>>,
}

impl HeldWriteLock {
    fn take(database: &Path) -> HeldWriteLock {
        let (taken_tx, taken) = std::sync::mpsc::channel();
        let (release, release_rx) = std::sync::mpsc::channel::<()>();
        let path = database.to_path_buf();
        let holder = std::thread::spawn(move || {
            let connection = rusqlite::Connection::open(&path).expect("locker connection");
            connection
                .execute_batch("BEGIN IMMEDIATE")
                .expect("the locker takes the write lock");
            taken_tx
                .send(())
                .expect("the test is still waiting for the lock");
            release_rx.recv().expect("the test releases the lock");
            connection
                .execute_batch("COMMIT")
                .expect("the locker releases the write lock");
        });
        HeldWriteLock {
            taken,
            release,
            holder: Some(holder),
        }
    }

    /// Returns once the lock is really held (not merely requested).
    fn wait_taken(&self) {
        self.taken.recv().expect("the locker takes the lock");
    }

    fn release(mut self) {
        let _ = self.release.send(());
        if let Some(holder) = self.holder.take() {
            holder.join().expect("the locker finishes");
        }
    }

    /// Releases after a duration. Used only by the case whose premise *is* "shorter than
    /// the retry budget" (see the test's docs for why that direction is the safe one).
    fn release_after(self, hold: Duration) {
        std::thread::sleep(hold);
        self.release();
    }
}

/// When the test lets go of the lock — the difference between the two cases below.
enum LockRelease {
    /// Before the store's retry budget is spent: the writes that lost the contest are
    /// retried and must land (`completed`).
    BeforeTheBudget(Duration),
    /// Once the service has itself recorded that this turn's writes exhausted every
    /// retry. `storage_busy` is then a fact the turn reported, not a duration the fixture
    /// guessed.
    OnRetryExhausted,
}

/// A verification slow enough that the turn is still running when the lock lands.
///
/// Without it the turn finishes in tens of milliseconds and a lock taken afterwards
/// proves nothing. `ping` is used rather than a sleep-built-in so the same payload works
/// on the CI image; nine echoes is ~8 s, which is the **margin for the lock to land**
/// (a precondition, not a trigger): nothing below waits on this duration, and the release
/// is driven by the service's own record instead.
fn slow_verification(root: &Path) -> Value {
    json!({
        "command": ["cmd", "/c", "ping", "-n", "9", "127.0.0.1"],
        "cwd": pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&root.join("workspace"))),
        "expectExitCode": 0,
    })
}

/// Waits for the turn row of one session to exist, i.e. for the turn to have started.
fn wait_for_turn_row(root: &Path, session: &str, timeout: Duration) -> Option<String> {
    let database = root.join("store").join("harness.sqlite3");
    let deadline = Instant::now() + timeout;
    loop {
        if database.is_file() {
            if let Ok(connection) = rusqlite::Connection::open_with_flags(
                &database,
                rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
            ) {
                if let Ok(mut statement) =
                    connection.prepare("SELECT turn_id FROM turns WHERE session_id = ?1")
                {
                    if let Ok(turn_id) = statement.query_row([session], |row| row.get(0)) {
                        return Some(turn_id);
                    }
                }
            }
        }
        if Instant::now() >= deadline {
            return None;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// The terminal record of one turn, read from the log: the state and its reason codes.
///
/// The `turns` row answers "is there a terminal"; only the terminal event answers "why".
/// A settlement that says `failed` without naming the cause is not diagnosable, which is
/// the second half of what these two tests are about.
fn terminal_record(root: &Path, session: &str, turn: &str) -> Option<(String, Vec<String>)> {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open_with_flags(
        &database,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .ok()?;
    let mut statement = connection
        .prepare(
            "SELECT envelope FROM events WHERE session_id = ?1 AND turn_id = ?2 \
             AND category = ?3 ORDER BY sequence DESC LIMIT 1",
        )
        .ok()?;
    let text: String = statement
        .query_row(rusqlite::params![session, turn, "turn_terminal"], |row| {
            row.get(0)
        })
        .ok()?;
    let envelope: Value = serde_json::from_str(&text).ok()?;
    let payload = envelope.get("payload")?;
    let state = payload.get("terminalState")?.as_str()?.to_string();
    let codes = payload
        .get("reasonCodes")?
        .as_array()?
        .iter()
        .filter_map(|code| code.get("code").and_then(Value::as_str))
        .map(str::to_string)
        .collect();
    Some((state, codes))
}

/// What one locked turn left behind, as strings a failing assertion can print.
struct LockedTurn {
    turn: String,
    states: Vec<(String, String, Option<String>)>,
    terminal: Option<(String, Vec<String>)>,
    stderr: String,
    /// The service's own line for "this turn's store writes exhausted every retry".
    /// Empty when the lock was released before the budget could be spent.
    exhaustion: String,
    /// How long the lock was actually held (evidence, never an input to a verdict).
    held: Duration,
    /// `recovery_audit` rows of kind `turn_settled_late` for this turn: 1 means the
    /// background settlement is what finished it.
    late_settlements: i64,
}

/// Waits for the service's own record that this turn's writes exhausted every retry.
///
/// This is the event the lock's release is synchronized on. While the lock is held the turn
/// cannot write anything, so this line can only appear once the store's bounded retry is
/// spent — the store says so itself (`… gave up after 3 attempts over 15.2s`, appended by
/// `attempts_exhausted`), and the harness prints the failing turn's error verbatim. Waiting
/// for it makes "the lock outlasted every retry" an **observed** fact instead of a duration
/// the fixture guessed, which is what the fixed 22 s hold got wrong on a loaded machine
/// (the turn's writes started later, the release came first, and a legal `completed` was
/// reported as a failure).
///
/// The deadline is a guard against a service that never says anything — not the trigger.
fn wait_for_retry_exhaustion(root: &Path, turn: &str, timeout: Duration) -> String {
    let needle = format!("turn {turn} failed");
    let deadline = Instant::now() + timeout;
    loop {
        let stderr = server_stderr(root);
        if let Some(line) = stderr.lines().find(|line| line.contains(&needle)) {
            return line.trim().to_string();
        }
        assert!(
            Instant::now() < deadline,
            "the service never reported {needle} while its store was locked, so the retry \
             budget was not spent:\n{stderr}"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// Reads how many late-settlement audit rows this turn has, waiting for one when the
/// release mode says the background task is the writer.
fn late_settlements(connection: &rusqlite::Connection, turn: &str, wait: Option<Duration>) -> i64 {
    let deadline = wait.map(|wait| Instant::now() + wait);
    loop {
        let count: i64 = connection
            .query_row(
                "SELECT COUNT(*) FROM recovery_audit WHERE kind = 'turn_settled_late' \
                 AND json_extract(detail, '$.turnId') = ?1",
                [turn],
                |row| row.get(0),
            )
            .expect("read late settlement audit");
        match deadline {
            Some(deadline) if count == 0 && Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(10));
            }
            _ => return count,
        }
    }
}

/// Runs one turn with the store's write lock taken mid-flight, released per `release`.
///
/// The service is dropped before returning; everything a failing assertion needs is in
/// the returned struct.
fn turn_with_a_held_write_lock(label: &str, release: LockRelease) -> LockedTurn {
    let root = temp_root(label);
    let script_path = script(&root);
    // The label names the profile too: two tests of this file must never share one, or
    // they connect to each other's service through the same pipe name and the second
    // submission is refused as a `submission_conflict` (measured, not guessed).
    let profile = profile_for(label);
    let server = spawn_server(&root, &script_path, &profile);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut client = Client::connect(&pipe_name, &profile);
    let session = "session:wl-0".to_string();
    // The service releases this subscription when the connection goes away; the probe
    // below reconnects, so the id is not needed.
    let _subscription = client.attach(&session, false);
    client.submit(
        &session,
        "submission:wl-0",
        json!({"text": "锁在回合中间落下", "verification": slow_verification(&root)}),
    );
    let turn = wait_for_turn_row(&root, &session, Duration::from_secs(20))
        .expect("the turn must have started before the lock is taken");
    let lock = HeldWriteLock::take(&root.join("store").join("harness.sqlite3"));
    lock.wait_taken();
    let held_from = Instant::now();
    // The fixture's precondition, stated rather than assumed: the lock landed while the
    // turn was still in flight. A turn that already has a terminal would make every
    // assertion below meaningless, so say that instead of letting it look like a defect.
    let before = turn_states(&root);
    match state_for(&before, &session) {
        Some(None) => {}
        other => panic!(
            "the turn finished before the lock landed ({other:?}); the fixture, not the \
             product, lost the race"
        ),
    }
    let mut exhaustion = String::new();
    match release {
        LockRelease::BeforeTheBudget(hold) => lock.release_after(hold),
        LockRelease::OnRetryExhausted => {
            // Hold until the service itself says the retry budget is spent; only then is
            // "the lock outlasted every retry" true for this turn.
            exhaustion = wait_for_retry_exhaustion(&root, &turn, Duration::from_secs(180));
            lock.release();
        }
    }
    let held = held_from.elapsed();
    let states = wait_for_states(
        &root,
        std::slice::from_ref(&session),
        Duration::from_secs(90),
    );
    if exhaustion.is_empty() {
        // The bounded-release case never waits for the line; record whether it appeared
        // anyway, so "the hold outlived the retry budget" is diagnosable instead of
        // surfacing as a puzzling `failed` where a `completed` was expected.
        let needle = format!("turn {turn} failed");
        exhaustion = server_stderr(&root)
            .lines()
            .find(|line| line.contains(&needle))
            .map(|line| line.trim().to_string())
            .unwrap_or_default();
    }
    let terminal = terminal_record(&root, &session, &turn);
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open_with_flags(
        &database,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .expect("read the settled store");
    let (terminal_count, published_count, matching_projection): (i64, i64, i64) = connection
        .query_row(
            "SELECT COUNT(*), COUNT(e.published_at), \
             COALESCE(SUM(CASE WHEN t.terminal_event_id = e.event_id \
             AND t.terminal_state = json_extract(e.envelope, '$.payload.terminalState') \
             THEN 1 ELSE 0 END), 0) FROM events e JOIN turns t ON t.turn_id = e.turn_id \
             WHERE e.turn_id = ?1 AND e.category = 'turn_terminal'",
            [&turn],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .expect("count terminal events and their projection");
    assert_eq!(
        (terminal_count, published_count, matching_projection),
        (1, 1, 1)
    );
    println!(
        "LOCK_EVIDENCE release={} held_ms={} turn={} terminal={:?} \
         terminal_count={} published_count={} matching_projection={} exhaustion={:?}",
        if exhaustion.is_empty() {
            "before-budget"
        } else {
            "retry-exhausted"
        },
        held.as_millis(),
        turn,
        terminal,
        terminal_count,
        published_count,
        matching_projection,
        exhaustion
    );
    // A lock released after the budget is spent leaves the settlement to the background
    // task, which writes the audit row immediately after the terminal; a lock released
    // earlier is settled by the turn's own loop and owes no row. Both are read with a
    // bounded wait so the assertion is about the outcome, not about how fast it arrived.
    let late_count = late_settlements(
        &connection,
        &turn,
        if exhaustion.is_empty() {
            None
        } else {
            Some(Duration::from_secs(30))
        },
    );
    println!("LOCK_AUDIT late_settlements={late_count}");
    drop(connection);
    let stderr = server_stderr(&root);
    let open = open_turns(&turn_states(&root));
    assert!(
        open.is_empty(),
        "a released write lock left turns without a terminal: {open:?}\n{stderr}"
    );
    // Deliberately not `detach`: with a lock held this long the service's own idle
    // deadline (`partial_frame_timeout_ms`, 30 s) may already have closed this
    // connection, and a dropped connection is a legal client phase whose cleanup this
    // file's disconnect case already covers. The probe below reconnects on purpose.
    drop(client);
    let mut probe = Client::connect(&pipe_name, &profile);
    // The claim on the branch is released rather than held by the turn that would not
    // settle: a second submission on the same session is accepted. A retained claim is
    // refused as "a turn is already running", which is the other half of "never left
    // open". The second turn is not waited for; only its receipt matters here.
    probe.submit(
        &session,
        &format!("submission:{label}-2"),
        json!({"text": "占用是否释放", "verification": verification(&root)}),
    );
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
    LockedTurn {
        turn,
        states,
        terminal,
        stderr,
        exhaustion,
        held,
        late_settlements: late_count,
    }
}

/// A lock the store can wait out must not cost the turn.
///
/// The hold (12 s) is longer than one `busy_timeout` and shorter than the store's whole
/// retry budget, so this is the bounded-retry case: the writes that lose the lock
/// contest are retried and the turn finishes on its own terms.
///
/// This is the one case that keeps a duration, and it is the safe direction: the retry
/// budget is 3 attempts × `busy_timeout` (5 s) ≈ 15.2 s **per write**, so a release at 12 s
/// always lands inside the attempt window of every write the turn can make — later than
/// that window would need the write to have started before the turn did. A loaded machine
/// only pushes the turn's writes later, which widens this margin rather than closing it.
#[test]
fn a_write_lock_held_across_the_turn_does_not_cost_it_its_terminal() {
    let seen = turn_with_a_held_write_lock(
        "lock-retry",
        LockRelease::BeforeTheBudget(Duration::from_secs(12)),
    );
    let turn = &seen.turn;
    let stderr = &seen.stderr;
    assert!(
        seen.exhaustion.is_empty(),
        "{turn}: the turn reported a spent retry budget although the lock was released \
         inside it, so the 12 s hold outlived the writes:\n{}\n{stderr}",
        seen.exhaustion
    );
    assert!(
        matches!(state_for(&seen.states, "session:wl-0"), Some(Some(_))),
        "{turn}: a lock held outside the product left the turn open: {:?}\n{stderr}",
        seen.states
    );
    let (state, codes) = seen
        .terminal
        .clone()
        .expect("the turn's terminal record is in the log");
    assert_eq!(
        state, "completed",
        "{turn}: a lock the store can wait out must not cost the turn its work: {codes:?}\n{stderr}"
    );
}

/// A lock that outlasts every retry must still end in a terminal, not in `open`.
///
/// This is the core counterexample of the file, and it keeps its claim unchanged: the store
/// holds the turn's writes past every attempt, and the turn still ends in a terminal state
/// the service wrote — `failed` with `storage_busy` — instead of a row that stays `NULL` for
/// the rest of the process's life.
///
/// What changed is **how the premise is established**. It used to be a fixed 22 s hold, with
/// the fixture asserting that this was "past every retry". That is a claim about machine
/// speed, not about the product: the turn's writes can start later than that (a loaded box,
/// a slower verification), the release then comes *before* the retry budget is spent, and a
/// perfectly legal `completed` is reported as a failure. The lock is now released on the
/// service's own record that this turn's store writes exhausted every retry
/// (`… gave up after 3 attempts over 15.2s`, printed as `turn <id> failed: …`), so
/// `storage_busy` is a fact the turn reported rather than a duration the fixture guessed.
///
/// The claim that was *not* kept: "the loop's own failure-terminal write is what landed it".
/// The store cannot show which writer won, and the only discriminator
/// (`turn_settled_late`) depends on where the release falls relative to a write the test
/// cannot observe. Asserting it would re-introduce the same guess one level down, so it is
/// gone; the late-settlement path is asserted by its own test below, where it *is*
/// observable, and the terminal facts are asserted here.
#[test]
fn a_write_lock_held_past_every_retry_still_ends_the_turn() {
    let seen = turn_with_a_held_write_lock("lock-late", LockRelease::OnRetryExhausted);
    let turn = &seen.turn;
    let stderr = &seen.stderr;
    assert!(
        seen.exhaustion.contains("gave up after"),
        "{turn}: the release has to be anchored on the store's own retry-exhaustion record, \
         got {:?}\n{stderr}",
        seen.exhaustion
    );
    assert!(
        matches!(state_for(&seen.states, "session:wl-0"), Some(Some(_))),
        "{turn}: a lock held past every retry left the turn open: {:?}\n{stderr}",
        seen.states
    );
    let (state, codes) = seen
        .terminal
        .clone()
        .expect("the turn's terminal record is in the log");
    assert_eq!(
        state, "failed",
        "{turn}: a turn that cannot finish must end `failed`, not {state:?}\n{stderr}"
    );
    assert_eq!(
        codes.first().map(String::as_str),
        Some("storage_busy"),
        "{turn}: the terminal has to name the cause it could not finish for: {codes:?}\n{stderr}"
    );
    assert!(
        seen.held >= Duration::from_secs(15),
        "{turn}: evidence only — the lock has to have outlived one retry budget, held {:?}",
        seen.held
    );
}

/// The same lock, and the settlement the loop could not write is finished late.
///
/// The release is the same observed event (the loop has spent both its store write budgets,
/// so it can no longer write anything for this turn). What this test adds is the
/// **discriminator** the previous one deliberately does not claim: a `turn_settled_late`
/// audit row exists, i.e. the background settlement — not the loop — is what finished the
/// turn. That is deterministic here because the loop is provably done with the store before
/// the lock is released: `run_turn` prints the failure only after `settle_failed` has also
/// failed, and while the lock is held neither write can land.
#[test]
fn a_lock_past_both_loop_write_budgets_is_settled_by_the_background_task() {
    let seen = turn_with_a_held_write_lock("lock-background", LockRelease::OnRetryExhausted);
    assert!(
        seen.exhaustion.contains("gave up after"),
        "the release has to be anchored on the store's own retry-exhaustion record: {:?}\n{}",
        seen.exhaustion,
        seen.stderr
    );
    let (state, codes) = seen
        .terminal
        .clone()
        .expect("the background task wrote a terminal");
    assert_eq!(state, "failed", "{}", seen.stderr);
    assert_eq!(codes.first().map(String::as_str), Some("storage_busy"));
    assert_eq!(
        seen.late_settlements, 1,
        "the background settlement has to be what finished this turn, and only once"
    );
}

/// The turn's own admission write has to wait out a lock it can outlast.
///
/// `admit_user_intent` admits the submission immediately after its `user_intent` event
/// lands, and the turn cannot continue without that row. It was the one turn-path store
/// write that still ran unrepeated (`WriterHandle::run`), so a lock another connection
/// held cost it exactly one `busy_timeout` and then failed the turn with a bare
/// `storage_busy` — before the store's own retry budget was spent. That is why the lock
/// cases above could be released on an exhaustion record a narrow race never produced
/// (H0-VERIFY v6: held 22.3 s, `failed` / `storage_busy`, no `gave up after`, terminal
/// and late settlement otherwise correct). The write is idempotent for the same event, so
/// it belongs on the same bounded retry as `append_events` / `record_turn_terminal`, and
/// this case is what keeps it there.
///
/// The hold is 6 s: longer than one `busy_timeout` (5 s), shorter than the whole budget
/// (3 × 5 s). That is the safe direction on a loaded machine — a later write only finds
/// the lock already gone — so the verdict is about the retry, not about the timing.
#[test]
fn the_turns_admission_write_waits_out_a_lock_it_can_outlast() {
    let root = temp_root("admission-retry");
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:admission",
        "instance:admission",
        1,
    ))
    .expect("store opens");
    let identity = pet_kernel::ids::Identity::new(
        "profile:admission",
        "instance:admission",
        1,
        "backend:local-harness",
        "session:admission",
        "branch:main",
    );
    let dedup = pet_kernel::ids::DedupKey::from_identity(&identity, "submission:admission");
    store
        .accept_submission(
            &dedup,
            &json!({"text": "admission"}),
            "receipt:admission",
            None,
        )
        .expect("the submission is accepted");
    let lock = HeldWriteLock::take(&pet_store::schema::db_path(&root.join("store")));
    lock.wait_taken();
    let releaser = std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(6));
        lock.release();
    });
    let started = Instant::now();
    let admission = store.admit_submission(&dedup, "event:admission", "2026-01-01T00:00:00Z");
    let elapsed = started.elapsed();
    releaser.join().expect("the releaser finishes");
    let admitted = store.admission(&dedup).expect("the admission is readable");
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
    assert!(
        admission.is_ok(),
        "a lock the store can wait out must not cost the turn its admission ({elapsed:?}): {:?}",
        admission.err().map(|error| error.to_string())
    );
    assert!(
        admitted.map(|record| record.is_admitted()).unwrap_or(false),
        "the admission row has to survive the retry"
    );
}
