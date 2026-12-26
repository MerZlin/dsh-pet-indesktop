use super::*;
use pet_kernel::event::{Category, EventEnvelope};
use pet_rpc::Fanout;
use std::sync::{mpsc, Mutex};
use tokio::sync::oneshot;

struct Gate {
    ready: oneshot::Sender<()>,
    release: mpsc::Receiver<()>,
}

impl Gate {
    fn reach(self) {
        self.ready.send(()).unwrap();
        tokio::task::block_in_place(|| self.release.recv_timeout(WAIT).expect("release boundary"));
    }
}

struct DeliveryGate(Arc<pet_rpc::Server>, Mutex<Option<Gate>>);

impl Fanout for DeliveryGate {
    fn durable(&self, event: &EventEnvelope) {
        if event.category == Category::Delivery {
            let gate = self.1.lock().unwrap().take();
            if let Some(gate) = gate {
                gate.reach();
            }
        }
        self.0.durable(event);
    }

    fn display(&self, update: pet_rpc::DisplayFanout) {
        self.0.display(update);
    }

    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
        self.0.diagnostic(identity, kind, note);
    }

    fn request_approval<'a>(
        &'a self,
        request: pet_rpc::ApprovalFanoutRequest,
    ) -> BoxFut<'a, pet_rpc::ApprovalFanoutReply> {
        self.0.request_approval(request)
    }
}

async fn boundary(stop_first: bool, verified: bool) {
    let (capture, captured) = std::sync::mpsc::channel();
    let f = Fixture::with_script(|workspace| {
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            write_call(&workspace.join("changed.txt")),
            ScriptedTurn::text("Wrote the result."),
        ])));
        capture.send(provider.clone()).unwrap();
        provider
    });
    let provider = captured.recv().unwrap();
    let server = pet_rpc::Server::new(f.harness.clone());
    let (ready, reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    let gate = Gate {
        ready,
        release: blocked,
    };
    if stop_first {
        pet_loop::test_terminal_boundary::install(
            f.identity.session_id.clone(),
            Box::new(move || gate.reach()),
        );
        f.harness.attach_fanout(server.clone());
    } else {
        f.harness.attach_fanout(Arc::new(DeliveryGate(
            server.clone(),
            Mutex::new(Some(gate)),
        )));
    }
    let mut submitter = f.connect(server.clone()).await;
    let mut stopper = f.connect(server).await;
    let mut payload = json!({"text":"write the result"});
    if verified {
        let command = if cfg!(windows) {
            json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit", "0"])
        } else {
            json!(["/bin/sh", "-c", "exit 0"])
        };
        payload["verification"] = json!({"command":command,"cwd":".","expectExitCode":0});
    }
    let submission = submitter.call(3, "session.submit", json!({"identity":f.identity.to_value(),"submission":{"submissionId":"submission:boundary","payload":payload}})).await;
    let turn = submission["receipt"]["turnId"].as_str().unwrap();
    tokio::time::timeout(WAIT, reached)
        .await
        .expect("reach boundary")
        .unwrap();
    let calls = provider.call_count();
    let scope = f.identity.with_turn(turn);
    if !stop_first {
        let result = stopper
            .call(
                3,
                "event.fetch",
                json!({"identity":f.identity.to_value(),"fromSequence":1,"limitEvents":200}),
            )
            .await;
        let terminals: Vec<_> = result["events"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|frame| frame["envelope"]["category"] == "turn_terminal")
            .collect();
        assert_eq!(terminals.len(), 1, "{result}");
        assert_eq!(terminals[0]["envelope"]["identity"]["turnId"], turn);
    }
    let cancel = stopper
        .response(
            4,
            "turn.cancel",
            json!({"identity":scope.to_value(),"reason":"user_stop"}),
        )
        .await;
    if stop_first {
        let again = stopper
            .response(
                5,
                "turn.cancel",
                json!({"identity":scope.to_value(),"reason":"owner_destroy"}),
            )
            .await;
        assert_eq!(again["result"]["cancelRequested"], true, "{again}");
    }
    release.send(()).unwrap();
    let terminal = submitter.terminal(turn).await;
    if stop_first {
        assert_eq!(cancel["result"]["cancelRequested"], true, "{cancel}");
        assert_eq!(
            terminal["payload"]["terminalState"], "cancelled",
            "{terminal}"
        );
        loop {
            let frame = submitter.next().await;
            if frame["params"]["envelope"]["category"] == "cancel_resolution" {
                break;
            }
        }
    } else {
        assert_eq!(cancel["error"]["code"], -32042, "{cancel}");
        assert_eq!(
            terminal["payload"]["terminalState"],
            if verified {
                "completed"
            } else {
                "delivered_unverified"
            }
        );
        assert_eq!(terminal["payload"]["quiescence"]["cancelRequested"], false);
    }
    let events = f
        .harness
        .store()
        .read_all_events(&scope.session_id, &scope.branch_id)
        .unwrap();
    let count = |category| {
        events
            .iter()
            .filter(|e| e.category == category && e.identity.turn_id.as_deref() == Some(turn))
            .count()
    };
    assert_eq!(count(Category::TurnTerminal), 1);
    assert_eq!(count(Category::Delivery), usize::from(!stop_first));
    assert_eq!(count(Category::VerificationEvidence), usize::from(verified));
    assert_eq!(count(Category::CancelResolution), usize::from(stop_first));
    if stop_first {
        let resolution = events
            .iter()
            .find(|e| e.category == Category::CancelResolution)
            .unwrap();
        assert_eq!(resolution.payload["requestedBy"], "user");
        assert_eq!(
            resolution.payload["partialFacts"].as_array().unwrap().len(),
            1
        );
        assert!(resolution.payload["partialResultsRef"].is_object());
        assert_eq!(
            resolution.payload["partialResultsRef"],
            terminal["payload"]["partialResultsRef"]
        );
    }
    assert_eq!(provider.call_count(), calls);
    assert_eq!(
        std::fs::read_to_string(f.harness.config().workspace.join("changed.txt")).unwrap(),
        "changed"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn stop_first_verified() {
    boundary(true, true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn stop_first_fifth_state() {
    boundary(true, false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn publish_first_verified() {
    boundary(false, true).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn publish_first_fifth_state() {
    boundary(false, false).await;
}

async fn recover_boundary(statement: &str, expected_state: &str) {
    let f = Fixture::new(scripted(vec![ScriptedTurn::text("answer")]));
    let mut client = f.rpc().await;
    f.sql()
        .execute_batch(&format!(
            "CREATE TRIGGER terminal_fault BEFORE {statement} ON events \
         WHEN NEW.category = 'turn_terminal' AND NOT EXISTS \
         (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed') \
         BEGIN SELECT RAISE(ABORT, 'fixture terminal fault'); END;"
        ))
        .unwrap();
    let turn = f
        .submit("submission:fault", json!({"text":"answer"}))
        .unwrap()
        .unwrap();
    let terminal = client.terminal(&turn).await;
    assert_eq!(terminal["payload"]["terminalState"], expected_state);
    let store = f.harness.store();
    let durable = store
        .durable_turn_terminal(&f.identity.session_id, &f.identity.branch_id, &turn)
        .unwrap()
        .unwrap();
    let projected = store.turn(&turn).unwrap().unwrap();
    assert_eq!(terminal["eventId"], durable.event_id);
    assert_eq!(
        projected.terminal_event_id.as_deref(),
        Some(durable.event_id.as_str())
    );
    assert!(f
        .harness
        .running_turn(&f.identity.session_id, &f.identity.branch_id)
        .is_none());
    let events = store
        .read_all_events(&f.identity.session_id, &f.identity.branch_id)
        .unwrap();
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::TurnTerminal)
            .count(),
        1
    );
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::Delivery)
            .count(),
        1
    );
}

#[tokio::test]
async fn append_failure_inherits_seal_and_recovers_once() {
    recover_boundary("INSERT", "failed").await;
}

#[tokio::test]
async fn publish_failure_replays_original_durable_batch() {
    recover_boundary("UPDATE OF published_at", "delivered_unverified").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn goal_terminal_waits_for_fold_without_accepting_stop() {
    let f = Fixture::new(scripted(vec![ScriptedTurn::text("draft for review")]));
    let service = GoalService::new(f.harness.store().clone());
    service.save(GoalRecord::create(
        "goal:boundary", "review the draft", &f.harness.config().workspace_id,
        "config:test", serde_json::from_value(json!({"mode":"all","criteria":[
            {"id":"criterion:review","statement":"Review draft","kind":"manual","required":true,"evidence":{},"independence":"user_attested"}
        ]})).unwrap(), GoalBudget::default(), true,
    ).unwrap(), None, "mutation:create").unwrap();
    let server = pet_rpc::Server::new(f.harness.clone());
    let (ready, reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    f.harness.attach_fanout(Arc::new(DeliveryGate(
        server.clone(),
        Mutex::new(Some(Gate {
            ready,
            release: blocked,
        })),
    )));
    let mut submitter = f.connect(server.clone()).await;
    let mut stopper = f.connect(server).await;
    let submission = submitter.call(3, "session.submit", json!({"identity":f.identity.to_value(),"submission":{"submissionId":"submission:goal-boundary","payload":{"text":"draft","goalContinuation":{"goalId":"goal:boundary","expectedRevision":1}}}})).await;
    let turn = submission["receipt"]["turnId"].as_str().unwrap();
    tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
    let result = stopper
        .response(
            3,
            "turn.cancel",
            json!({"identity":f.identity.with_turn(turn).to_value()}),
        )
        .await;
    let (_, goal) = service.read("goal:boundary").unwrap().unwrap();
    release.send(()).unwrap();
    assert_ne!(goal.last_turn_id.as_deref(), Some(turn));
    assert_eq!(result["error"]["code"], -32042, "{result}");
    submitter.terminal(turn).await;
    assert_eq!(
        service
            .read("goal:boundary")
            .unwrap()
            .unwrap()
            .1
            .last_turn_id
            .as_deref(),
        Some(turn)
    );
}

#[tokio::test]
async fn old_stop_cannot_cancel_the_new_owner() {
    let provider = Arc::new(PanicGate::default());
    let f = Fixture::new(provider.clone());
    let server = pet_rpc::Server::new(f.harness.clone());
    f.harness.attach_fanout(server.clone());
    let mut submitter = f.connect(server.clone()).await;
    let mut stopper = f.connect(server).await;
    let old = f
        .submit("submission:old", json!({"text":"first"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, provider.started.notified())
        .await
        .unwrap();
    provider.unwind.notify_one();
    submitter.terminal(&old).await;
    let new = f
        .submit("submission:new", json!({"text":"second"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, provider.started.notified())
        .await
        .unwrap();
    let refused = stopper
        .response(
            3,
            "turn.cancel",
            json!({"identity":f.identity.with_turn(&old).to_value()}),
        )
        .await;
    assert_eq!(refused["error"]["code"], -32042);
    assert_eq!(refused["error"]["data"]["runningTurnId"], new);
    provider.unwind.notify_one();
    let terminal = submitter.terminal(&new).await;
    assert_eq!(terminal["payload"]["quiescence"]["cancelRequested"], false);
}

/// The writes an accepted Stop depends on, each blocked once.
///
/// Every arm is "the first write of this kind failed, the live settlement that
/// followed it succeeded": the harness records `turn_failed` before it hands the
/// turn to recovery, so a trigger that ignores that row fires for the runner and
/// not for the recovery attempt.
#[derive(Clone, Copy)]
enum StopFault {
    TerminalInsert,
    TerminalPublish,
    Projection,
    ResolutionInsert,
}

impl StopFault {
    fn trigger(self) -> &'static str {
        match self {
            StopFault::TerminalInsert => {
                "CREATE TRIGGER cancel_fault BEFORE INSERT ON events
                 WHEN NEW.category = 'turn_terminal'
                  AND json_extract(NEW.envelope, '$.payload.terminalState') = 'cancelled'
                  AND NOT EXISTS (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed')
                 BEGIN SELECT RAISE(ABORT, 'fixture cancelled terminal fault'); END;"
            }
            StopFault::TerminalPublish => {
                "CREATE TRIGGER cancel_fault BEFORE UPDATE OF published_at ON events
                 WHEN NEW.category = 'turn_terminal'
                  AND json_extract(NEW.envelope, '$.payload.terminalState') = 'cancelled'
                  AND NOT EXISTS (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed')
                 BEGIN SELECT RAISE(ABORT, 'fixture cancelled publish fault'); END;"
            }
            StopFault::Projection => {
                "CREATE TRIGGER cancel_fault BEFORE UPDATE OF terminal_state ON turns
                 WHEN NEW.terminal_state = 'cancelled'
                  AND NOT EXISTS (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed')
                 BEGIN SELECT RAISE(ABORT, 'fixture cancelled projection fault'); END;"
            }
            StopFault::ResolutionInsert => {
                "CREATE TRIGGER cancel_fault BEFORE INSERT ON events
                 WHEN NEW.category = 'cancel_resolution' AND NOT EXISTS
                 (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed')
                 BEGIN SELECT RAISE(ABORT, 'fixture resolution fault'); END;"
            }
        }
    }
}

/// One accepted Stop, one arm of the commit path broken: the turn must still read
/// back as one Cancelled, one resolution, no Delivery, the file written once and
/// no model call after the ack.
async fn accepted_stop_survives(fault: StopFault) {
    let (capture, captured) = mpsc::channel();
    let f = Fixture::with_script(|workspace| {
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            write_call(&workspace.join("changed.txt")),
            ScriptedTurn::text("Wrote the result."),
        ])));
        capture.send(provider.clone()).unwrap();
        provider
    });
    let provider = captured.recv().unwrap();
    let mut client = f.rpc().await;
    let (ready, reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    pet_loop::test_terminal_boundary::install(
        f.identity.session_id.clone(),
        Box::new(move || {
            Gate {
                ready,
                release: blocked,
            }
            .reach()
        }),
    );
    let turn = f
        .submit(
            "submission:cancel-fault",
            json!({"text":"write the result"}),
        )
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
    let calls = provider.call_count();
    let scope = f.identity.with_turn(&turn);
    f.sql().execute_batch(fault.trigger()).unwrap();
    let before = pet_kernel::time::now_rfc3339_millis();
    let stop = client
        .response(
            3,
            "turn.cancel",
            json!({"identity":scope.to_value(),"reason":"owner_destroy"}),
        )
        .await;
    let after = pet_kernel::time::now_rfc3339_millis();
    release.send(()).unwrap();
    assert_eq!(stop["result"]["cancelRequested"], true, "{stop}");
    let terminal = client.terminal(&turn).await;
    assert_eq!(
        terminal["payload"]["terminalState"], "cancelled",
        "{terminal}"
    );
    assert_eq!(
        terminal["payload"]["reasonCodes"][0]["code"], "owner_destroyed",
        "{terminal}"
    );
    let store = f.harness.store();
    until(|| {
        store
            .turn(&turn)
            .unwrap()
            .is_some_and(|row| row.terminal_event_id.is_some())
    })
    .await;
    let durable = store
        .durable_turn_terminal(&scope.session_id, &scope.branch_id, &turn)
        .unwrap()
        .expect("the accepted Stop must leave a durable terminal");
    assert_eq!(terminal["eventId"], durable.event_id, "{terminal}");
    assert_eq!(
        store
            .turn(&turn)
            .unwrap()
            .unwrap()
            .terminal_event_id
            .as_deref(),
        Some(durable.event_id.as_str())
    );
    let events = store
        .read_all_events(&scope.session_id, &scope.branch_id)
        .unwrap();
    let count = |category| {
        events
            .iter()
            .filter(|e| {
                e.category == category && e.identity.turn_id.as_deref() == Some(turn.as_str())
            })
            .count()
    };
    assert_eq!(count(Category::TurnTerminal), 1);
    assert_eq!(count(Category::CancelResolution), 1);
    assert_eq!(count(Category::Delivery), 0);
    assert_eq!(count(Category::ToolCall), 1, "the tool must not run twice");
    assert_eq!(count(Category::ToolResult), 1);
    let resolution = events
        .iter()
        .find(|e| {
            e.category == Category::CancelResolution
                && e.identity.turn_id.as_deref() == Some(turn.as_str())
        })
        .unwrap();
    assert_eq!(resolution.payload["requestedBy"], "owner_process");
    assert_eq!(resolution.payload["cancelReason"], "owner_destroy");
    let requested_at = resolution.payload["requestedAt"].as_str().unwrap();
    assert!(
        before.as_str() <= requested_at && requested_at <= after.as_str(),
        "the recovered resolution must carry the accepted request time, not its own: \
         {requested_at} outside [{before}, {after}]"
    );
    // The same reference the readable terminal states, from the same ledger entry the
    // real file left behind.
    assert_eq!(
        resolution.payload["partialResultsRef"],
        terminal["payload"]["partialResultsRef"]
    );
    assert!(
        terminal["payload"]["partialResultsRef"].is_object(),
        "{terminal}"
    );
    assert_eq!(
        resolution.payload["toolResolutions"][0]["outcome"],
        "succeeded"
    );
    assert_eq!(provider.call_count(), calls);
    assert_eq!(
        std::fs::read_to_string(f.harness.config().workspace.join("changed.txt")).unwrap(),
        "changed"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn accepted_stop_survives_terminal_insert_failure() {
    accepted_stop_survives(StopFault::TerminalInsert).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn accepted_stop_survives_terminal_publish_failure() {
    accepted_stop_survives(StopFault::TerminalPublish).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn accepted_stop_survives_projection_failure() {
    accepted_stop_survives(StopFault::Projection).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn accepted_stop_survives_resolution_insert_failure() {
    accepted_stop_survives(StopFault::ResolutionInsert).await;
}

#[tokio::test]
async fn start_failure_does_not_expose_an_open_turn() {
    let f = Fixture::new(scripted(vec![ScriptedTurn::text("answer")]));
    f.sql()
        .execute_batch(
            "CREATE TRIGGER start_fault BEFORE INSERT ON turns
         BEGIN SELECT RAISE(ABORT, 'fixture start fault'); END;",
        )
        .unwrap();
    assert!(f
        .submit("submission:start-fault", json!({"text":"answer"}))
        .is_err());
    assert!(f
        .harness
        .running_turn(&f.identity.session_id, &f.identity.branch_id)
        .is_none());
}

#[tokio::test]
async fn dropped_run_once_at_provider_gate_leaves_a_settled_branch() {
    use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};

    let provider = Arc::new(PanicGate::default());
    let f = Fixture::new(provider.clone());
    let mut client = f.rpc().await;
    let payload = json!({"text":"wait at provider"});
    let mut run = Box::pin(f.harness.run_once(
        f.identity.with_turn("turn:dropped-one-shot"),
        "submission:dropped-one-shot",
        &payload,
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        },
    ));
    tokio::select! {
        report = &mut run => panic!("run ended before gate: {report:?}"),
        reached = tokio::time::timeout(WAIT, provider.started.notified()) => reached.unwrap(),
    }
    drop(run);
    provider.unwind.notify_one();
    let terminal = tokio::time::timeout(
        Duration::from_secs(4),
        client.terminal("turn:dropped-one-shot"),
    )
    .await
    .expect("live Harness must still settle the dropped one-shot");
    assert_eq!(terminal["payload"]["terminalState"], "failed");
    let turn = f
        .submit("submission:after-drop", json!({"text":"continue"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, provider.started.notified())
        .await
        .unwrap();
    provider.unwind.notify_one();
    client.terminal(&turn).await;
}

#[tokio::test]
async fn recovery_retries_after_a_non_lock_refusal() {
    let f = Fixture::new(scripted(vec![ScriptedTurn::text("answer")]));
    let mut client = f.rpc().await;
    let sql = f.sql();
    sql.execute_batch(
        "CREATE TRIGGER terminal_fault BEFORE INSERT ON events
         WHEN NEW.category = 'turn_terminal'
         BEGIN SELECT RAISE(ABORT, 'fixture prolonged terminal fault'); END;",
    )
    .unwrap();
    let turn = f
        .submit("submission:retry-recovery", json!({"text":"answer"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, async {
        loop {
            if sql
                .query_row(
                    "SELECT count(*) FROM recovery_audit WHERE kind = 'turn_settlement_refused'",
                    [],
                    |r| r.get::<_, u64>(0),
                )
                .unwrap()
                > 0
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .unwrap();
    assert_eq!(
        f.harness
            .running_turn(&f.identity.session_id, &f.identity.branch_id)
            .as_deref(),
        Some(turn.as_str())
    );
    sql.execute_batch("DROP TRIGGER terminal_fault;").unwrap();
    let terminal = tokio::time::timeout(Duration::from_secs(4), client.terminal(&turn))
        .await
        .expect("repaired store must be retried by live recovery");
    assert_eq!(terminal["payload"]["terminalState"], "failed");
}

#[tokio::test]
async fn startup_reuses_the_original_terminal_with_or_without_publication() {
    for published in [false, true] {
        let f = Fixture::new(scripted(vec![ScriptedTurn::text("answer")]));
        let turn = f
            .submit("submission:restart-projection", json!({"text":"answer"}))
            .unwrap()
            .unwrap();
        let store = f.harness.store();
        let original = tokio::time::timeout(WAIT, async {
            loop {
                if let Some(row) = store.turn(&turn).unwrap() {
                    if let Some(id) = row.terminal_event_id {
                        break store.event_by_id(&id).unwrap().unwrap();
                    }
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .unwrap();
        let sql = f.sql();
        sql.execute("UPDATE turns SET terminal_state = NULL, terminal_event_id = NULL, terminal_at = NULL WHERE turn_id = ?1", [&turn]).unwrap();
        if !published {
            sql.execute("UPDATE events SET published_at = NULL WHERE turn_id = ?1 AND category IN ('delivery', 'turn_terminal')", [&turn]).unwrap();
        }
        let repaired = pet_loop::recovery::recover(store, &f.harness.instance_identity()).unwrap();
        assert_eq!(repaired.model_calls, 0);
        assert_eq!(repaired.tool_reruns, 0);
        let row = store.turn(&turn).unwrap().unwrap();
        assert_eq!(
            row.terminal_event_id.as_deref(),
            Some(original.event_id.as_str())
        );
        assert_eq!(row.terminal_state.as_deref(), Some("delivered_unverified"));
        let events = store
            .read_all_events(&f.identity.session_id, &f.identity.branch_id)
            .unwrap();
        for category in [Category::Delivery, Category::TurnTerminal] {
            assert_eq!(events.iter().filter(|e| e.category == category).count(), 1);
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn accepted_stop_survives_runner_panic_before_cancel_batch() {
    let (capture, captured) = mpsc::channel();
    let f = Fixture::with_script(|workspace| {
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            write_call(&workspace.join("changed.txt")),
            ScriptedTurn::text("Wrote the result."),
            ScriptedTurn::text("After the settled stop."),
        ])));
        capture.send(provider.clone()).unwrap();
        provider
    });
    let provider = captured.recv().unwrap();
    let mut client = f.rpc().await;
    let (ready, reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    pet_loop::test_terminal_boundary::install(
        f.identity.session_id.clone(),
        Box::new(move || {
            Gate {
                ready,
                release: blocked,
            }
            .reach();
            panic!("runner panicked before building the accepted cancel batch");
        }),
    );
    let turn = f
        .submit("submission:pre-batch", json!({"text":"write the result"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
    let calls = provider.call_count();
    let scope = f.identity.with_turn(&turn);
    for (id, reason) in [(3, "owner_destroy"), (4, "user_stop")] {
        let stop = client
            .response(
                id,
                "turn.cancel",
                json!({"identity":scope.to_value(),"reason":reason}),
            )
            .await;
        assert_eq!(stop["result"]["cancelRequested"], true, "{stop}");
    }
    release.send(()).unwrap();
    let terminal = client.terminal(&turn).await;
    assert_eq!(terminal["payload"]["terminalState"], "cancelled");
    assert_eq!(
        terminal["payload"]["reasonCodes"][0]["code"],
        "owner_destroyed"
    );
    let events = f
        .harness
        .store()
        .read_all_events(&scope.session_id, &scope.branch_id)
        .unwrap();
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::TurnTerminal)
            .count(),
        1
    );
    assert!(events.iter().all(|e| e.category != Category::Delivery));
    let resolutions: Vec<_> = events
        .iter()
        .filter(|e| e.category == Category::CancelResolution)
        .collect();
    assert_eq!(resolutions.len(), 1);
    let record = &resolutions[0].payload;
    assert_eq!(record["cancelReason"], "owner_destroy");
    assert_eq!(record["requestedBy"], "owner_process");
    assert_eq!(record["quiescenceAttested"], false);
    assert_eq!(record["executionQuiescent"], false);
    assert_eq!(
        record["partialResultsRef"],
        terminal["payload"]["partialResultsRef"]
    );
    assert_eq!(record["toolResolutions"][0]["outcome"], "succeeded");
    assert_eq!(provider.call_count(), calls);
    assert_eq!(
        std::fs::read_to_string(f.harness.config().workspace.join("changed.txt")).unwrap(),
        "changed"
    );

    // B1: a stop the recovery settled must not leave the branch held forever. The *record*
    // may honestly say "not proven stopped" (this process panicked, so it never witnessed
    // the stop); the *claim* may not keep the branch for a fact nobody can reconcile — here
    // there is no open operation and no unknown side effect, so there is nothing a person
    // could close and nothing to wait for.
    let follow_up = f
        .submit("submission:after-settled-stop", json!({"text":"continue"}))
        .expect("a stop the recovery settled must not refuse the next turn");
    let follow_up = follow_up.expect("the follow-up is a real turn");
    let store = f.harness.store();
    tokio::time::timeout(WAIT, async {
        loop {
            let done = store
                .turn(&follow_up)
                .unwrap()
                .is_some_and(|row| row.terminal_event_id.is_some());
            if done {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("the follow-up turn reaches its terminal");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn projection_repair_does_not_need_the_old_branch_claim() {
    struct TerminalGate(Arc<pet_rpc::Server>, Mutex<Option<Gate>>);
    impl Fanout for TerminalGate {
        fn durable(&self, event: &EventEnvelope) {
            if event.category == Category::TurnTerminal {
                let gate = self.1.lock().unwrap().take();
                if let Some(gate) = gate {
                    gate.reach();
                }
            }
            self.0.durable(event);
        }
        fn display(&self, update: pet_rpc::DisplayFanout) {
            self.0.display(update);
        }
        fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
            self.0.diagnostic(identity, kind, note);
        }
        fn request_approval<'a>(
            &'a self,
            request: pet_rpc::ApprovalFanoutRequest,
        ) -> BoxFut<'a, pet_rpc::ApprovalFanoutReply> {
            self.0.request_approval(request)
        }
    }
    let f = Fixture::new(scripted(vec![
        ScriptedTurn::text("first"),
        ScriptedTurn::text("second"),
    ]));
    let (ready, reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    let server = pet_rpc::Server::new(f.harness.clone());
    f.harness.attach_fanout(Arc::new(TerminalGate(
        server.clone(),
        Mutex::new(Some(Gate {
            ready,
            release: blocked,
        })),
    )));
    let _client = f.connect(server).await;
    let old = f
        .submit("submission:old-projection", json!({"text":"first"}))
        .unwrap()
        .unwrap();
    tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
    let store = f.harness.store();
    let terminal = store
        .read_turn_terminal(&f.identity.session_id, &f.identity.branch_id, Some(&old))
        .unwrap()
        .unwrap();
    f.sql().execute_batch(&format!(
        "CREATE TRIGGER old_projection_fault BEFORE UPDATE OF terminal_state ON turns
         WHEN NEW.turn_id = '{old}' AND NOT EXISTS (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed')
         BEGIN SELECT RAISE(ABORT, 'fixture old projection fault'); END;"
    )).unwrap();
    let new = f.submit("submission:new-projection", json!({"text":"second"}));
    release.send(()).unwrap();
    let new = new.unwrap().unwrap();
    until(|| {
        [old.as_str(), new.as_str()]
            .iter()
            .all(|id| store.turn(id).unwrap().unwrap().terminal_event_id.is_some())
    })
    .await;
    assert_eq!(
        store
            .turn(&old)
            .unwrap()
            .unwrap()
            .terminal_event_id
            .as_deref(),
        Some(terminal.event_id.as_str())
    );
    assert_eq!(
        store.turn(&new).unwrap().unwrap().terminal_state.as_deref(),
        Some("delivered_unverified")
    );
}

/// A correction offered after the turn's last steering admission is taken by the
/// closing pass. The step after that admission fails, so the terminal is written by
/// the settlement that follows; it must still name the correction exactly once, and
/// the correction must never reach the model.
#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn closing_steering_note_survives_a_settlement_fault() {
    let (capture, captured) = mpsc::channel();
    let f = Fixture::with_script(|workspace| {
        let mut turn = write_call(&workspace.join("changed.txt"));
        // Hold the only model call open, so the correction is offered after the round's
        // own admission and lands in the closing window this test is about.
        turn.delay_ms = Some(3000);
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![turn])));
        capture.send(provider.clone()).unwrap();
        provider
    });
    let provider = captured.recv().unwrap();
    let mut client = f.rpc().await;
    let sql = f.sql();
    // A refused result write leaves the operation `started`, so the closing pass has an
    // operation to settle — and that settlement is the step that fails.
    sql.execute_batch(
        "CREATE TRIGGER refuse_paired_result BEFORE INSERT ON events
         WHEN NEW.category = 'tool_result'
          AND json_extract(NEW.envelope, '$.payload.pairState') = 'paired'
         BEGIN SELECT RAISE(ABORT, 'fixture result write failure'); END;",
    )
    .unwrap();
    sql.execute_batch(
        "CREATE TRIGGER settle_fault BEFORE INSERT ON events
         WHEN NEW.category = 'operation_transition'
          AND json_extract(NEW.envelope, '$.payload.toState') = 'unknown'
          AND NOT EXISTS (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed')
         BEGIN SELECT RAISE(ABORT, 'fixture settlement fault'); END;",
    )
    .unwrap();
    let turn = f
        .submit(
            "submission:closing-steer",
            json!({"text":"write the result"}),
        )
        .unwrap()
        .unwrap();
    provider.wait_for_call().await;
    let correction = "keep this correction";
    let steer = "submission:closing-steer-correction";
    assert_eq!(
        f.submit(
            steer,
            json!({"turnId":turn,"intentKind":"steering","text":correction})
        )
        .unwrap()
        .as_deref(),
        Some(turn.as_str())
    );
    let terminal = client.terminal(&turn).await;
    assert_eq!(terminal["payload"]["terminalState"], "failed", "{terminal}");
    let pending: Vec<&str> = terminal["payload"]["pendingItems"]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| item.as_str().unwrap())
        .collect();
    assert_eq!(
        pending.iter().filter(|item| item.contains(steer)).count(),
        1,
        "the correction saved for the next turn must be named exactly once: {terminal}"
    );
    // Saved, not sent: the model's only request predates the admission.
    assert_eq!(provider.call_count(), 1);
    assert!(!serde_json::to_string(&provider.requests())
        .unwrap()
        .contains(correction));
    let store = f.harness.store();
    let events = store
        .read_all_events(&f.identity.session_id, &f.identity.branch_id)
        .unwrap();
    let admitted: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::UserIntent && event.payload["submissionId"] == steer
        })
        .collect();
    assert_eq!(admitted.len(), 1, "the correction must be admitted once");
    assert!(
        admitted[0].watermark.published_at.is_some(),
        "the admission must be published"
    );
    let receipts: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::SteeringReceipt && event.payload["submissionId"] == steer
        })
        .collect();
    assert_eq!(
        receipts
            .iter()
            .map(|event| event.payload["status"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["accepted", "deferred"]
    );
    let terminal_event = events
        .iter()
        .find(|event| event.event_id == terminal["eventId"])
        .unwrap();
    assert!(receipts.last().unwrap().sequence < terminal_event.sequence);
    assert_eq!(
        std::fs::read_to_string(f.harness.config().workspace.join("changed.txt")).unwrap(),
        "changed"
    );
}

/// Opens a harness over an existing store root, with the session this file's restart test
/// speaks for. Called twice on the same root: the second call is the restart.
fn open_store_harness(
    store_root: &std::path::Path,
    workspace: &std::path::Path,
    provider: Arc<dyn Provider>,
) -> (Arc<Harness>, Identity) {
    let mut config = HarnessConfig::new(store_root, workspace);
    config.workspace_id = "workspace:restart-steering".into();
    let harness = Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    );
    let mut identity = harness.instance_identity();
    identity.session_id = "session:restart-steering".into();
    identity.branch_id = "branch:main".into();
    (harness, identity)
}

fn submit_turn(
    harness: &Harness,
    identity: &Identity,
    submission: &str,
    payload: Value,
) -> Result<Option<String>, pet_rpc::RpcFault> {
    let receipt = harness.accept(identity, submission, &payload, None)?;
    harness.start_turn(identity, receipt.receipt(), submission, &payload)
}

/// A correction admitted while the turn was closing survives the process that admitted it.
///
/// The live path answers "what still waits for the next turn?" from its in-memory queue,
/// and a restart has no queue. What it does have is the admission itself: a `user_intent`
/// with `intentKind: steering`, written after the turn's last answer. This test ends the
/// process with the terminal unwritten — the runtime that owns the late settlement is
/// dropped — and reopens the same store, so recovery can only work from the log.
///
/// Two corrections are admitted. The first is carried by an answered request, so the
/// model has read it and the restart must not name it again. The second arrives while
/// that second request is in flight, and the round then fails on its tool result (the
/// fault is installed only once the first round has committed), so the closing pass
/// admits it after the last answer and nothing ever sends it: it belongs to the next
/// turn, and the terminal this restart writes must name it exactly once.
#[test]
fn a_restart_names_steering_admitted_at_close_exactly_once() {
    let root = TestRoot(std::env::temp_dir().join(format!(
        "pet-restart-steering-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    )));
    let workspace = root.0.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store_root = root.0.join("store");
    let session = "session:restart-steering";
    let branch = "branch:main";

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        {
            let mut first = write_call(&workspace.join("changed.txt"));
            first.delay_ms = Some(1_500);
            first
        },
        {
            let mut second = write_call(&workspace.join("second.txt"));
            second.delay_ms = Some(1_500);
            second
        },
    ])));
    let runtime = tokio::runtime::Runtime::new().expect("runtime");
    let (harness, identity) = open_store_harness(&store_root, &workspace, provider.clone());
    let sql = rusqlite::Connection::open(pet_store::schema::db_path(&store_root))
        .expect("fixture connection");
    // The fixture writes triggers while the store is running, so it waits its turn.
    sql.execute_batch("PRAGMA busy_timeout = 5000;")
        .expect("busy timeout");
    // Only the terminal is refused from the start; the store answers every request, which
    // is what leaves the row open for the restart to find.
    sql.execute_batch(
        "CREATE TRIGGER terminal_fault BEFORE INSERT ON events
         WHEN NEW.category = 'turn_terminal'
         BEGIN SELECT RAISE(ABORT, 'fixture terminal fault'); END;",
    )
    .expect("terminal fault");

    let (turn, consumed, deferred) = runtime.block_on(async {
        let store = harness.store();
        let turn = submit_turn(
            &harness,
            &identity,
            "submission:restart-steering",
            json!({"text":"write the result"}),
        )
        .expect("the turn starts")
        .expect("a turn id");
        tokio::time::timeout(WAIT, provider.wait_for_call())
            .await
            .expect("the first request");
        let consumed = "submission:steer-consumed";
        assert_eq!(
            submit_turn(
                &harness,
                &identity,
                consumed,
                json!({"turnId":turn,"intentKind":"steering","text":"answer briefly"})
            )
            .expect("accepted")
            .as_deref(),
            Some(turn.as_str())
        );
        // The round that follows admits the correction above and then asks; offering the
        // next one while that request is open is what makes it the closing pass's.
        until(|| provider.call_count() >= 2).await;
        // The first round has committed; from here on a tool result cannot be written, so
        // this round's operation is the one the turn fails on.
        sql.execute_batch(
            "CREATE TRIGGER refuse_paired_result BEFORE INSERT ON events
             WHEN NEW.category = 'tool_result'
              AND json_extract(NEW.envelope, '$.payload.pairState') = 'paired'
             BEGIN SELECT RAISE(ABORT, 'fixture result write failure'); END;",
        )
        .expect("result fault");
        let deferred = "submission:steer-deferred";
        assert_eq!(
            submit_turn(
                &harness,
                &identity,
                deferred,
                json!({"turnId":turn,"intentKind":"steering","text":"keep this correction"})
            )
            .expect("accepted")
            .as_deref(),
            Some(turn.as_str())
        );
        // The refused tool result ends the turn; its closing pass admits the correction,
        // and the terminal write it then attempts is refused too.
        until(|| {
            store
                .read_all_events(session, branch)
                .expect("read the log")
                .iter()
                .any(|event| {
                    event.category == Category::UserIntent
                        && event.payload["submissionId"] == deferred
                })
        })
        .await;
        until(|| {
            sql.query_row(
                "SELECT count(*) FROM recovery_audit WHERE kind = 'turn_settlement_refused'",
                [],
                |row| row.get::<_, u64>(0),
            )
            .expect("audit readable")
                > 0
        })
        .await;
        let events = store
            .read_all_events(session, branch)
            .expect("read the log");
        assert!(
            store
                .read_turn_terminal(session, branch, Some(&turn))
                .expect("terminal readable")
                .is_none(),
            "the fixture is only a restart if no terminal was written"
        );
        assert!(
            store
                .turn(&turn)
                .expect("row readable")
                .expect("row exists")
                .terminal_state
                .is_none(),
            "the turn has to stay open for the restart to settle it"
        );
        let admitted = |id: &str| {
            events
                .iter()
                .filter(|event| {
                    event.category == Category::UserIntent && event.payload["submissionId"] == id
                })
                .count()
        };
        assert_eq!(admitted(consumed), 1, "each correction is admitted once");
        assert_eq!(admitted(deferred), 1, "each correction is admitted once");
        let consumed_sequence = events
            .iter()
            .find(|event| event.payload["submissionId"] == consumed)
            .expect("admission")
            .sequence;
        assert!(
            events.iter().any(|event| {
                event.category == Category::ModelMessage && event.sequence > consumed_sequence
            }),
            "the first correction is only `consumed` because a later answer exists"
        );
        (turn, consumed.to_owned(), deferred.to_owned())
    });

    // The process ends here: the runtime that would retry the settlement is dropped, and
    // the store's lease is released once every handle is gone. Then the faults go away —
    // the restart is about a missing queue, not a broken store.
    drop(harness);
    drop(runtime);
    sql.execute_batch("DROP TRIGGER IF EXISTS terminal_fault;")
        .expect("fault dropped");
    sql.execute_batch("DROP TRIGGER IF EXISTS refuse_paired_result;")
        .expect("fault dropped");
    drop(sql);

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("a fresh turn"),
    ])));
    let runtime = tokio::runtime::Runtime::new().expect("runtime");
    runtime.block_on(async {
        let (reopened, identity) = open_store_harness(&store_root, &workspace, provider.clone());
        assert_eq!(identity.session_id, session);
        let store = reopened.store();
        let recovery = reopened.recovery().expect("the restart runs recovery");
        assert_eq!(
            (recovery.model_calls, recovery.tool_reruns),
            (0, 0),
            "recovery neither asks the model nor re-runs a tool"
        );
        assert_eq!(
            recovery.settled.len(),
            1,
            "the open turn is the one the restart settles"
        );
        assert_eq!(
            provider.call_count(),
            0,
            "the restart must not send a model request"
        );

        let row = store
            .turn(&turn)
            .expect("row readable")
            .expect("row survives");
        assert_eq!(row.terminal_state.as_deref(), Some("failed"));
        let terminal = store
            .read_turn_terminal(session, branch, Some(&turn))
            .expect("terminal readable")
            .expect("the restart writes the terminal the dead process could not");
        assert_eq!(
            row.terminal_event_id.as_deref(),
            Some(terminal.event_id.as_str()),
            "the projection must name the terminal this restart wrote"
        );
        let pending: Vec<&str> = terminal.payload["pendingItems"]
            .as_array()
            .expect("pendingItems")
            .iter()
            .map(|item| item.as_str().expect("a note"))
            .collect();
        assert_eq!(
            pending
                .iter()
                .filter(|note| note.contains(deferred.as_str()))
                .count(),
            1,
            "the correction admitted at close must be named exactly once: {pending:?}"
        );
        assert_eq!(
            pending
                .iter()
                .filter(|note| note.contains(consumed.as_str()))
                .count(),
            0,
            "a correction the model already read must not be named again: {pending:?}"
        );

        let events = store
            .read_all_events(session, branch)
            .expect("read the log");
        assert_eq!(
            events
                .iter()
                .filter(|event| event.category == Category::TurnTerminal)
                .count(),
            1,
            "a turn has exactly one terminal"
        );
        assert_eq!(
            events
                .iter()
                .filter(|event| event.category == Category::ToolCall)
                .count(),
            2,
            "the restart must not dispatch a tool again"
        );
        assert_eq!(
            events
                .iter()
                .filter(|event| event.category == Category::ModelMessage)
                .count(),
            2,
            "the restart must not send a request: the log keeps the two the dead process sent"
        );
        assert_eq!(
            std::fs::read_to_string(workspace.join("changed.txt")).expect("first write"),
            "changed"
        );
        assert_eq!(
            std::fs::read_to_string(workspace.join("second.txt")).expect("second write"),
            "changed"
        );
    });
    drop(runtime);
}

#[test]
fn restart_does_not_claim_in_flight_steering_was_unsent() {
    let root = TestRoot(std::env::temp_dir().join(format!(
        "pet-steering-in-flight-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    )));
    let workspace = root.0.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let store_root = root.0.join("store");
    let correction = "use the revised wording";
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        {
            let mut first = write_call(&workspace.join("changed.txt"));
            first.delay_ms = Some(1_500);
            first
        },
        {
            let mut second = ScriptedTurn::text("answer");
            second.delay_ms = Some(60_000);
            second
        },
    ])));
    let runtime = tokio::runtime::Runtime::new().unwrap();
    let (harness, identity) = open_store_harness(&store_root, &workspace, provider.clone());
    let turn = runtime.block_on(async {
        let turn = submit_turn(
            &harness,
            &identity,
            "submission:in-flight",
            json!({"text":"write the result"}),
        )
        .unwrap()
        .unwrap();
        tokio::time::timeout(WAIT, provider.wait_for_call())
            .await
            .unwrap();
        submit_turn(
            &harness,
            &identity,
            "submission:in-flight-steering",
            json!({
                "turnId": turn, "intentKind": "steering", "text": correction,
            }),
        )
        .unwrap();
        // The provider bumps its call counter and notifies *before* it records the
        // request, so a waiter on the counter can wake with one request in the vector.
        // Wait on the fact this assertion reads instead.
        until(|| provider.requests().len() == 2).await;
        assert!(format!("{:?}", provider.requests()[1]).contains(correction));
        let events = harness
            .store()
            .read_all_events(&identity.session_id, &identity.branch_id)
            .unwrap();
        let admission = events
            .iter()
            .find(|e| e.payload["submissionId"] == "submission:in-flight-steering")
            .unwrap();
        assert!(!events
            .iter()
            .any(|e| e.category == Category::ModelMessage && e.sequence > admission.sequence));
        turn
    });
    drop(harness);
    drop(runtime);

    let (reopened, _) = open_store_harness(&store_root, &workspace, scripted(vec![]));
    let terminal = reopened
        .store()
        .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&turn))
        .unwrap()
        .unwrap();
    let note = terminal.payload["pendingItems"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .find(|note| note.contains("submission:in-flight-steering"))
        .expect("the correction is still available for the next turn");
    assert!(
        note.contains("saved in this branch for the next turn"),
        "{note}"
    );
    assert!(!note.contains("not sent to the model"), "{note}");
}

#[test]
fn restart_repairs_cancelled_append_before_publish() {
    restart_repairs_cancelled(false, false);
}

#[test]
fn restart_repairs_cancelled_publish_before_projection() {
    restart_repairs_cancelled(true, false);
}

/// The same two breakpoints, on a turn whose **real verifier already produced its evidence**:
/// the stop is accepted at the terminal boundary after `VerificationEvidence` is durable, so
/// the cancelled terminal must keep that state's own contract (no verdict borrowed into
/// `verificationId`, `finalizationAttempts` 0) while the evidence event itself is preserved
/// byte for byte — same id, same payload, and nothing re-runs on the repair.
#[test]
fn restart_repairs_a_cancelled_verified_turn_append_before_publish() {
    restart_repairs_cancelled(false, true);
}

#[test]
fn restart_repairs_a_cancelled_verified_turn_publish_before_projection() {
    restart_repairs_cancelled(true, true);
}

fn restart_repairs_cancelled(published: bool, verified: bool) {
    let root = TestRoot(std::env::temp_dir().join(format!(
        "pet-restart-cancel-{published}-{verified}-{}",
        std::process::id()
    )));
    let workspace = root.0.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let store_root = root.0.join("store");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        write_call(&workspace.join("changed.txt")),
        ScriptedTurn::text("Wrote the result."),
    ])));
    let runtime = tokio::runtime::Runtime::new().unwrap();
    let (harness, mut identity) = open_store_harness(&store_root, &workspace, provider.clone());
    identity.session_id = format!("session:restart-cancel-{published}-{verified}");
    let sql = rusqlite::Connection::open(pet_store::schema::db_path(&store_root)).unwrap();
    let fault = if published {
        StopFault::Projection
    } else {
        StopFault::TerminalPublish
    };
    sql.execute_batch(&fault.trigger().replace(
        "AND NOT EXISTS (SELECT 1 FROM recovery_audit WHERE kind = 'turn_failed')",
        "",
    ))
    .unwrap();
    let mut payload = json!({"text":"write the result"});
    if verified {
        // A real verifier, run by the turn before the terminal boundary: `boundary(true, true)`
        // pins that this evidence exists when the stop wins, and the id below is its own.
        let command = if cfg!(windows) {
            json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit", "0"])
        } else {
            json!(["/bin/sh", "-c", "exit 0"])
        };
        payload["verification"] = json!({"command": command, "cwd": ".", "expectExitCode": 0});
    }
    let (turn, original, resolution, evidence) = runtime.block_on(async {
        let (ready, reached) = oneshot::channel();
        let (release, blocked) = mpsc::channel();
        pet_loop::test_terminal_boundary::install(
            identity.session_id.clone(),
            Box::new(move || {
                Gate {
                    ready,
                    release: blocked,
                }
                .reach()
            }),
        );
        let turn = submit_turn(&harness, &identity, "submission:restart-cancel", payload)
            .unwrap()
            .unwrap();
        tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
        let calls = provider.call_count();
        pet_rpc::Backend::cancel(&*harness, &identity, Some(&turn), "owner_destroy").unwrap();
        release.send(()).unwrap();
        until(|| {
            sql.query_row(
                "SELECT count(*) FROM recovery_audit WHERE kind = 'turn_settlement_refused'",
                [],
                |row| row.get::<_, u64>(0),
            )
            .unwrap()
                > 0
        })
        .await;
        let store = harness.store();
        let original = store
            .durable_turn_terminal(&identity.session_id, &identity.branch_id, &turn)
            .unwrap()
            .unwrap();
        let resolution = store
            .durable_cancel_resolution(&original.identity, &turn)
            .unwrap()
            .unwrap();
        assert_eq!(original.payload["terminalState"], "cancelled");
        assert_eq!(original.watermark.published_at.is_some(), published);
        assert_eq!(resolution.watermark.published_at.is_some(), published);
        assert_eq!(store.turn(&turn).unwrap().unwrap().terminal_event_id, None);
        assert_eq!(provider.call_count(), calls);
        let evidence: Vec<(String, Value)> = store
            .read_all_events(&identity.session_id, &identity.branch_id)
            .unwrap()
            .into_iter()
            .filter(|event| event.category == Category::VerificationEvidence)
            .map(|event| (event.event_id, event.payload))
            .collect();
        (turn, original, resolution, evidence)
    });
    drop(harness);
    drop(runtime);
    sql.execute_batch("DROP TRIGGER cancel_fault;").unwrap();
    drop(sql);

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![])));
    let (reopened, _) = open_store_harness(&store_root, &workspace, provider.clone());
    let recovery = reopened.recovery().unwrap();
    assert_eq!(
        (
            recovery.model_calls,
            recovery.tool_reruns,
            provider.call_count()
        ),
        (0, 0, 0)
    );
    let store = reopened.store();
    let row = store.turn(&turn).unwrap().unwrap();
    let repaired = store
        .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&turn))
        .unwrap()
        .unwrap();
    assert_eq!(
        row.terminal_event_id.as_deref(),
        Some(original.event_id.as_str())
    );
    assert_eq!(row.terminal_state.as_deref(), Some("cancelled"));
    assert_eq!(repaired.event_id, original.event_id);
    // Compare the full payload, including usage and verificationId if present.
    assert_eq!(repaired.payload, original.payload);
    if verified {
        // The verifier's own record is the evidence, and it is this turn's: a cancelled
        // branch states its contract (no borrowed verdict, no finalization) while the
        // evidence itself survives the repair untouched.
        assert_eq!(
            evidence.len(),
            1,
            "the real verifier produced exactly one evidence record: {evidence:?}"
        );
        let verification_id = evidence[0].1["verificationId"]
            .as_str()
            .expect("the evidence names the verification it is evidence of");
        assert!(
            verification_id.starts_with("verification:"),
            "{verification_id}"
        );
        assert_eq!(evidence[0].1["verdict"], "verified", "{:?}", evidence[0].1);
        assert_eq!(
            evidence[0].1["verificationResultDigest"]
                .as_str()
                .map(|digest| digest.starts_with("sha256:")),
            Some(true),
            "{:?}",
            evidence[0].1
        );
        assert_eq!(
            original.payload["verificationId"],
            Value::Null,
            "a cancelled branch never borrows the verdict into its terminal: {:?}",
            original.payload
        );
        assert_eq!(
            original.payload["finalizationAttempts"], 0,
            "{:?}",
            original.payload
        );
    }
    let events = store
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap();
    let by_category = |category| events.iter().filter(move |e| e.category == category);
    assert_eq!(by_category(Category::TurnTerminal).count(), 1);
    let resolutions: Vec<_> = by_category(Category::CancelResolution).collect();
    assert_eq!(resolutions.len(), 1);
    assert_eq!(resolutions[0].event_id, resolution.event_id);
    assert_eq!(resolutions[0].payload, resolution.payload);
    assert!(resolutions[0].watermark.published_at.is_some());
    assert_eq!(by_category(Category::Delivery).count(), 0);
    assert_eq!(by_category(Category::ToolCall).count(), 1);
    assert_eq!(by_category(Category::ToolResult).count(), 1);
    if verified {
        let after: Vec<(String, Value)> = by_category(Category::VerificationEvidence)
            .map(|event| (event.event_id.clone(), event.payload.clone()))
            .collect();
        assert_eq!(
            after, evidence,
            "the repair keeps the evidence's own id and payload, and adds no second record"
        );
    }
    assert_eq!(
        std::fs::read_to_string(workspace.join("changed.txt")).unwrap(),
        "changed"
    );
}

#[test]
fn restart_before_cancel_batch_uses_only_durable_facts() {
    let root =
        TestRoot(std::env::temp_dir().join(format!("pet-cancel-no-batch-{}", std::process::id())));
    let workspace = root.0.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let store_root = root.0.join("store");
    let runtime = tokio::runtime::Runtime::new().unwrap();
    let (harness, mut identity) = open_store_harness(
        &store_root,
        &workspace,
        scripted(vec![ScriptedTurn::text("answer")]),
    );
    identity.session_id = "session:cancel-no-batch".into();
    let (ready, reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    pet_loop::test_terminal_boundary::install(
        identity.session_id.clone(),
        Box::new(move || {
            Gate {
                ready,
                release: blocked,
            }
            .reach()
        }),
    );
    let sql = rusqlite::Connection::open(pet_store::schema::db_path(&store_root)).unwrap();
    sql.execute_batch("CREATE TRIGGER cancel_fault BEFORE INSERT ON events WHEN NEW.category = 'cancel_resolution' BEGIN SELECT RAISE(ABORT, 'no durable cancel batch'); END;").unwrap();
    let turn = runtime.block_on(async {
        let turn = submit_turn(
            &harness,
            &identity,
            "submission:cancel-no-batch",
            json!({"text":"wait"}),
        )
        .unwrap()
        .unwrap();
        tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
        pet_rpc::Backend::cancel(&*harness, &identity, Some(&turn), "owner_destroy").unwrap();
        release.send(()).unwrap();
        until(|| {
            sql.query_row(
                "SELECT count(*) FROM recovery_audit WHERE kind = 'turn_settlement_refused'",
                [],
                |row| row.get::<_, u64>(0),
            )
            .unwrap()
                > 0
        })
        .await;
        assert!(harness
            .store()
            .durable_turn_terminal(&identity.session_id, &identity.branch_id, &turn)
            .unwrap()
            .is_none());
        turn
    });
    drop(harness);
    drop(runtime);
    sql.execute_batch("DROP TRIGGER cancel_fault;").unwrap();
    drop(sql);
    let (reopened, _) = open_store_harness(&store_root, &workspace, scripted(vec![]));
    let store = reopened.store();
    let terminal = store
        .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&turn))
        .unwrap()
        .unwrap();
    assert_eq!(terminal.payload["terminalState"], "failed");
    assert_eq!(
        terminal.payload["reasonCodes"][0]["code"],
        "interrupted_by_restart"
    );
    let events = store
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap();
    assert!(events
        .iter()
        .all(|event| event.category != Category::CancelResolution));
    for event in events
        .iter()
        .filter(|event| event.category == Category::Delivery)
    {
        assert_eq!(event.payload["partial"], true);
        assert_eq!(
            event.payload["deliveryId"],
            format!("delivery:recovery-{}", turn.replace(':', "-"))
        );
    }
    let recovery = reopened.recovery().unwrap();
    assert_eq!((recovery.model_calls, recovery.tool_reruns), (0, 0));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn two_attempts_on_one_branch_recover_independently() {
    let root = TestRoot(std::env::temp_dir().join(format!("pet-two-owed-{}", std::process::id())));
    let workspace = root.0.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let store_root = root.0.join("store");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("first"),
        ScriptedTurn::text("second"),
        ScriptedTurn::text("third"),
    ])));
    let (harness, mut identity) = open_store_harness(&store_root, &workspace, provider.clone());
    // The terminal-boundary probe is one process-global map keyed by session, and the
    // tests in this binary run in parallel: with a shared id, a turn finishing in another
    // test would consume this test's gate, and the cancel would then land before this
    // turn ever asked the model. This test's turns get a session of their own.
    identity.session_id = format!("session:two-owed-{}", pet_kernel::time::now_epoch_millis());
    let sql = rusqlite::Connection::open(pet_store::schema::db_path(&store_root)).unwrap();
    sql.execute_batch("PRAGMA busy_timeout = 5000;").unwrap();
    sql.execute_batch(
        "CREATE TRIGGER first_projection_fault BEFORE UPDATE OF terminal_state ON turns \
         WHEN NEW.terminal_state = 'cancelled' AND NEW.turn_id IN (\
             SELECT turn_id FROM turns ORDER BY started_at LIMIT 1) \
         BEGIN SELECT RAISE(ABORT, 'fixture first projection fault'); END;",
    )
    .unwrap();
    let gate = || {
        let (ready, reached) = oneshot::channel();
        let (release, blocked) = mpsc::channel();
        pet_loop::test_terminal_boundary::install(
            identity.session_id.clone(),
            Box::new(move || {
                Gate {
                    ready,
                    release: blocked,
                }
                .reach()
            }),
        );
        (reached, release)
    };
    let (reached, release) = gate();
    let a = submit_turn(
        &harness,
        &identity,
        "submission:owed-a",
        json!({"text":"first"}),
    )
    .unwrap()
    .unwrap();
    tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
    pet_rpc::Backend::cancel(&*harness, &identity, Some(&a), "user_stop").unwrap();
    release.send(()).unwrap();
    until(|| {
        harness
            .store()
            .audit_log(100)
            .unwrap()
            .iter()
            .any(|row| row.kind == "turn_settlement_refused" && row.detail["turnId"] == a)
    })
    .await;
    let projected = |turn: &str| {
        harness
            .store()
            .turn(turn)
            .unwrap()
            .unwrap()
            .terminal_event_id
            .is_some()
    };
    assert!(!projected(&a));
    assert!(harness
        .store()
        .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&a))
        .unwrap()
        .is_some());
    let (reached, release) = gate();
    let b = submit_turn(
        &harness,
        &identity,
        "submission:owed-b",
        json!({"text":"second"}),
    )
    .unwrap()
    .unwrap();
    tokio::time::timeout(WAIT, reached).await.unwrap().unwrap();
    sql.execute_batch("CREATE TRIGGER second_append_fault BEFORE INSERT ON events WHEN NEW.category = 'turn_terminal' BEGIN SELECT RAISE(ABORT, 'fixture second append'); END;").unwrap();
    pet_rpc::Backend::cancel(&*harness, &identity, Some(&b), "user_stop").unwrap();
    release.send(()).unwrap();
    until(|| {
        harness
            .store()
            .audit_log(100)
            .unwrap()
            .iter()
            .any(|row| row.kind == "turn_failed" && row.detail["turnId"] == b)
    })
    .await;
    sql.execute_batch("DROP TRIGGER second_append_fault; DROP TRIGGER first_projection_fault;")
        .unwrap();
    until(|| projected(&a)).await;
    until(|| projected(&b)).await;
    assert_eq!(provider.call_count(), 2);
    let store = harness.store();
    let events = store
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap();
    for turn in [&a, &b] {
        for category in [Category::TurnTerminal, Category::CancelResolution] {
            assert_eq!(
                events
                    .iter()
                    .filter(|event| event.category == category
                        && event.identity.turn_id.as_ref() == Some(turn))
                    .count(),
                1
            );
        }
        assert_eq!(
            store.turn(turn).unwrap().unwrap().terminal_state.as_deref(),
            Some("cancelled")
        );
    }
    let c = submit_turn(
        &harness,
        &identity,
        "submission:owed-c",
        json!({"text":"third"}),
    )
    .unwrap()
    .unwrap();
    until(|| projected(&c)).await;
    assert_eq!(provider.call_count(), 3);
}
