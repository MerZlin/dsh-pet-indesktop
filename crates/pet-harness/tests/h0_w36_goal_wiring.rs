use pet_harness::goals::{
    AcceptanceSpec, GoalBudget, GoalDecision, GoalRecord, GoalService, GoalStatus,
};
use pet_harness::{Harness, HarnessConfig};
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use serde_json::{json, Value};
use std::sync::Arc;

fn harness(label: &str) -> Harness {
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let temp = std::env::temp_dir();
    let root = loop {
        let candidate = temp.join(format!(
            "w36-{label}-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        match std::fs::create_dir(&candidate) {
            Ok(()) => break candidate,
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => panic!("cannot create test root {}: {error}", candidate.display()),
        }
    };
    std::fs::create_dir(root.join("workspace")).unwrap();
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.workspace_id = "workspace:w36".into();
    config.interactive = true;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.mode = pet_kernel::PermissionMode::Interactive;
    Harness::open(config)
        .unwrap()
        .with_provider(Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("DONE"),
        ]))))
}
fn save(h: &Harness, kind: &str, evidence: Value) {
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({"mode":"all","criteria":[{"id":"criterion:one","statement":"deliver report","kind":kind,"required":true,"evidence":evidence,"independence":if kind == "manual" {"user_attested"} else {"machine"}}]})).unwrap();
    let goal = GoalRecord::create(
        "goal:w36",
        "deliver report",
        &h.config().workspace_id,
        "config:w36",
        acceptance,
        GoalBudget::default(),
        true,
    )
    .unwrap();
    GoalService::new(h.store().clone())
        .save(goal, None, "mutation:create")
        .unwrap();
}
async fn rubric_run(registered: bool) -> (Harness, GoalRecord) {
    let h = harness(if registered { "registered" } else { "missing" });
    let rubric = h.store().put_blob(b"require report").unwrap();
    if registered {
        let command = if cfg!(windows) {
            json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 0"])
        } else {
            json!(["/bin/sh", "-c", "exit 0"])
        };
        std::fs::write(h.store().root().join("goal-judges.json"), serde_json::to_vec(&json!({"judge:external":{"command":command,"timeoutMs":5000,"maxOutputBytes":4096}})).unwrap()).unwrap();
    }
    save(
        &h,
        "rubric",
        json!({"judgeRef":"judge:external","rubricRef":rubric.digest,"rubricSha":rubric.digest}),
    );
    let result = h
        .run_goal(
            "goal:w36",
            h.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    (h, result)
}
#[tokio::test]
async fn production_runner_without_judge_is_honest() {
    let (h, result) = rubric_run(false).await;
    assert_ne!(result.status, GoalStatus::Completed);
    let detail: Value = serde_json::from_slice(
        &h.store()
            .get_blob(&result.evidence[0].evidence_ref)
            .unwrap(),
    )
    .unwrap();
    assert_eq!(detail["status"], "judge_unavailable");
}
#[tokio::test]
async fn production_runner_loads_host_process_judge() {
    let (_, result) = rubric_run(true).await;
    assert_eq!(
        result.status,
        GoalStatus::Completed,
        "{}",
        result.next_action
    );
}
#[tokio::test]
async fn manual_attestation_travels_over_rpc_and_stays_unverified() {
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
    let h = harness("manual-rpc");
    save(&h, "manual", json!({}));
    let server = pet_rpc::Server::new(Arc::new(h.clone()));
    let (client, peer) = tokio::io::duplex(65536);
    let task = tokio::spawn(pet_rpc::server::serve_stream(server, peer));
    let (reader, mut writer) = tokio::io::split(client);
    let mut lines = BufReader::new(reader).lines();
    let mut identity = h.instance_identity();
    identity.turn_id = Some("turn:attest".into());
    for (id, method, params) in [
        (
            1,
            "hello",
            json!({"protocolVersion":"ipc/1","minProtocolVersion":"ipc/1","clientKind":"test","clientVersion":"1","transport":"windows-named-pipe","features":[]}),
        ),
        (
            2,
            "goal.attestManual",
            json!({"identity":identity.to_value(),"goalId":"goal:w36","expectedRevision":1,"criterionId":"criterion:one","workspaceDigest":pet_harness::goals::service::workspace_digest(&h.config().workspace).unwrap(),"attempt":1,"confirmationText":"I accept this report","mutationId":"mutation:attest"}),
        ),
    ] {
        writer
            .write_all(
                format!(
                    "{}\n",
                    json!({"jsonrpc":"2.0","id":id,"method":method,"params":params})
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        loop {
            let line = tokio::time::timeout(std::time::Duration::from_secs(10), lines.next_line())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            let reply: Value = serde_json::from_str(&line).unwrap();
            if reply["id"] != id {
                continue;
            }
            assert!(reply.get("error").is_none(), "{reply}");
            if id == 2 {
                assert_eq!(reply["result"]["status"], "completed");
                assert_eq!(
                    reply["result"]["evidence"][0]["independence"],
                    "user_attested"
                );
                assert!(
                    reply["result"]["nextAction"]
                        .as_str()
                        .is_some_and(|text| text.contains("user_attested")),
                    "the completion has to name the source of the proof: {reply}"
                );
            }
            break;
        }
    }
    drop(writer);
    drop(lines);
    task.await.unwrap().unwrap();
    let (_, goal) = GoalService::new(h.store().clone())
        .read("goal:w36")
        .unwrap()
        .unwrap();
    let detail: Value =
        serde_json::from_slice(&h.store().get_blob(&goal.evidence[0].evidence_ref).unwrap())
            .unwrap();
    assert_eq!(detail["confirmationText"], "I accept this report");
    assert_eq!(detail["identity"], identity.to_value());
    assert_eq!(
        goal.status,
        GoalStatus::Completed,
        "a person's attestation is the manual criterion's evidence"
    );
    assert_eq!(goal.last_decision, GoalDecision::Complete);
    assert_eq!(
        goal.evidence[0].independence,
        pet_harness::goals::Independence::UserAttested
    );
}

#[tokio::test]
async fn durable_document_digest_and_exec_scan_are_adopted_but_stdout_is_not() {
    use pet_providers::ScriptedToolCall;
    use std::io::Write;
    for document in [true, false] {
        let h = harness(if document { "document" } else { "exec" });
        let workspace = &h.config().workspace;
        let path = workspace.join(if document {
            "report.docx"
        } else {
            "report.txt"
        });
        let calls = if document {
            let file = std::fs::File::create(&path).unwrap();
            let mut zip = zip::ZipWriter::new(file);
            zip.start_file(
                "word/document.xml",
                zip::write::SimpleFileOptions::default(),
            )
            .unwrap();
            zip.write_all(br#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>old report</w:t></w:r></w:p></w:body></w:document>"#).unwrap();
            zip.finish().unwrap();
            vec![
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "doc.read".into(),
                    arguments: json!({"path":pet_kernel::paths::display_path(&path)}),
                    delay_ms: None,
                }]),
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "doc.replace".into(),
                    arguments: json!({"path":pet_kernel::paths::display_path(&path),"oldText":"old report","newText":"fresh report"}),
                    delay_ms: None,
                }]),
                ScriptedTurn::text("DONE"),
            ]
        } else {
            let (program, args) = if cfg!(windows) {
                (
                    "C:/Windows/System32/cmd.exe",
                    json!(["/D", "/C", "echo fresh report>report.txt"]),
                )
            } else {
                ("/bin/sh", json!(["-c", "echo fresh report > report.txt"]))
            };
            vec![
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "exec.run".into(),
                    arguments: json!({"program":program,"args":args,"cwd":pet_kernel::paths::display_path(workspace)}),
                    delay_ms: None,
                }]),
                ScriptedTurn::text("DONE"),
            ]
        };
        let h = h.with_provider(Arc::new(ScriptedProvider::new(Script::new(calls))));
        save(
            &h,
            "artifact",
            json!({"path":path.file_name().unwrap().to_str().unwrap(),"expect":{"exists":true,"sizeMin":1}}),
        );
        let mut identity = h.instance_identity();
        identity.session_id = "session:w36-artifact".into();
        identity.branch_id = "branch:w36-artifact".into();
        identity.turn_id = Some("turn:w36-artifact".into());
        h.run_once(
            identity.clone(),
            "submission:w36-artifact",
            &json!({"text":"edit report"}),
            pet_loop::TurnControl {
                cancel: pet_kernel::CancelToken::new(),
                display: Arc::new(pet_loop::NullDisplay),
                approvals: Arc::new(pet_loop::ScriptedBroker::new(
                    pet_loop::ApprovalDecision::Allow,
                )),
                steering: Arc::new(pet_loop::SharedSteering::new()),
            },
        )
        .await
        .unwrap();
        assert!(path.exists());
        let service = GoalService::new(h.store().clone()).with_artifact_verifier(
            pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
        );
        let observation = pet_harness::goals::TurnObservation {
            turn_id: identity.turn_id.clone().unwrap(),
            attempt: 1,
            workspace_digest: String::new(),
            content_digest: String::new(),
            action_digest: "action".into(),
            artifact_digest: "artifact".into(),
            new_facts_digest: "facts".into(),
            work_requests: 1,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: true,
            evidence: vec![],
        };
        let result = service
            .evaluate_turn("goal:w36", observation, &h.config().workspace, &identity)
            .await
            .unwrap();
        let detail: Value = serde_json::from_slice(
            &h.store()
                .get_blob(&result.evidence[0].evidence_ref)
                .unwrap(),
        )
        .unwrap();
        if document {
            assert_eq!(result.status, GoalStatus::Completed, "{detail}");
        } else {
            // W42: `exec.run`'s own before/after scan is now a durable fact
            // (`ToolArtifactSummary` in the result payload), so the file it produced is
            // checkable. It is checked, not taken on faith: the pass stands on a separate
            // process reading the bytes back, and the command's stdout envelope is still
            // not evidence of anything.
            assert_eq!(result.status, GoalStatus::Completed, "{detail}");
            assert_eq!(detail["status"], "artifact_checked", "{detail}");
            let observed = pet_kernel::canonical::sha256_digest(&std::fs::read(&path).unwrap());
            assert!(
                detail["result"]["evidence"]
                    .as_array()
                    .expect("an artifacts-mode result carries its evidence")
                    .iter()
                    .any(|item| item["confirms"] == "match"
                        && item["artifactRef"]
                            .as_str()
                            .is_some_and(|named| named.ends_with("report.txt"))
                        && item["digest"] == observed.as_str()),
                "the pass must stand on the bytes the checker read back, not on stdout: {detail}"
            );
        }
    }
}

#[test]
fn manual_rpc_rejects_empty_wrong_identity_and_stale_revision_without_evidence() {
    use pet_rpc::GoalPort;
    let h = harness("manual-invalid");
    save(&h, "manual", json!({}));
    let port = pet_harness::goals::HarnessGoalPort::new(
        h.store().clone(),
        &h.config().workspace_id,
        "config:w36",
    )
    .with_harness(h.clone());
    let identity = h.instance_identity().with_turn("turn:attest");
    let params = json!({"identity":identity.to_value(),"goalId":"goal:w36","expectedRevision":1,"criterionId":"criterion:one","workspaceDigest":pet_harness::goals::service::workspace_digest(&h.config().workspace).unwrap(),"attempt":1,"confirmationText":"accept","mutationId":"mutation:attest"});
    for (field, value) in [
        ("confirmationText", json!(" ")),
        ("confirmationText", json!("a".repeat(16001))),
        ("attempt", json!(0)),
        ("criterionId", json!("wrong")),
        ("workspaceDigest", json!("bad")),
    ] {
        let mut bad = params.clone();
        bad[field] = value;
        assert!(port.attest_manual(&bad).is_err());
    }
    for (field, value) in [
        ("profileId", json!("profile:wrong")),
        ("instanceId", json!("instance:wrong")),
        ("instanceEpoch", json!(99)),
        ("backendId", json!("backend:wrong")),
        ("turnId", Value::Null),
    ] {
        let mut bad = params.clone();
        bad["identity"][field] = value;
        assert!(port.attest_manual(&bad).is_err());
    }
    let mut stale = params;
    stale["expectedRevision"] = json!(99);
    assert_eq!(
        port.attest_manual(&stale).unwrap()["reason"],
        "revision_conflict"
    );
    assert!(GoalService::new(h.store().clone())
        .read("goal:w36")
        .unwrap()
        .unwrap()
        .1
        .evidence
        .is_empty());
}

#[tokio::test]
async fn invalid_host_judges_and_process_rejection_never_complete() {
    for registration in [
        json!({"command":[],"timeoutMs":5000,"maxOutputBytes":4096}),
        json!({"command":["relative-judge"],"timeoutMs":5000,"maxOutputBytes":4096}),
        json!({"command":["C:/missing/judge.exe"],"timeoutMs":0,"maxOutputBytes":4096}),
        json!({"command":if cfg!(windows) {json!(["C:/Windows/System32/cmd.exe","/D","/C","exit 7"])} else {json!(["/bin/sh","-c","exit 7"])},"timeoutMs":5000,"maxOutputBytes":4096}),
    ] {
        let h = harness("invalid-judge");
        let rubric = h.store().put_blob(b"rubric").unwrap();
        std::fs::write(
            h.store().root().join("goal-judges.json"),
            serde_json::to_vec(&json!({"judge:external":registration})).unwrap(),
        )
        .unwrap();
        save(
            &h,
            "rubric",
            json!({"judgeRef":"judge:external","rubricRef":rubric.digest,"rubricSha":rubric.digest}),
        );
        let result = h
            .run_goal(
                "goal:w36",
                h.instance_identity(),
                pet_kernel::CancelToken::new(),
            )
            .await
            .unwrap();
        assert_ne!(result.status, GoalStatus::Completed);
        assert!(!result.evidence[0].passed);
    }
}
