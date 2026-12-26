//! H0-W68-D2, tool side: `task.spawn` accepts a deadline and two time budgets, and says so in
//! its declaration.
//!
//! The service clamps and enforces the numbers (`pet-harness`, `h0_w68_d2_child_deadline.rs`);
//! this file is the other half of the seam: the schema the model reads, and the parse that turns
//! the model's words into the call the bridge hands over. A field declared but not parsed, or
//! parsed but not declared, is the failure mode both halves exist to catch.

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::CancelToken;
use pet_kernel::Identity;

use pet_tools::tasks::spawn_call;

fn context(root: &Path) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:w68",
            "instance:w68",
            1,
            "backend:w68",
            "session:parent",
            "branch:w68",
        )
        .with_turn("turn:w68"),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn workspace(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-w68-spawn-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("workspace");
    dir
}

#[test]
fn the_schema_declares_both_budgets_and_the_host_deadline() {
    // The descriptor is read off the real tool, with a control that is never called: a spawn is
    // not what this test is about.
    struct NeverCalled;
    impl pet_tools::tasks::TaskControl for NeverCalled {
        fn spawn(
            &self,
            _call: pet_tools::tasks::TaskSpawnCall,
        ) -> pet_kernel::ports::BoxFut<'_, Result<pet_tools::tasks::TaskSpawnReply, String>>
        {
            Box::pin(async { Err("not used".to_string()) })
        }
        fn list(&self, _parent_turn_id: &str) -> serde_json::Value {
            json!({})
        }
        fn read(&self, _task_id: &str) -> Result<serde_json::Value, String> {
            Err("not used".into())
        }
        fn cancel(&self, _task_id: &str) -> Result<serde_json::Value, String> {
            Err("not used".into())
        }
        fn finish(
            &self,
            _parent_turn_id: &str,
            _background: bool,
        ) -> pet_kernel::ports::BoxFut<'_, Result<serde_json::Value, String>> {
            Box::pin(async { Err("not used".to_string()) })
        }
    }
    let spawn = pet_tools::tasks::TaskSpawn::new(std::sync::Arc::new(NeverCalled));
    let descriptor = spawn.descriptor();
    let parameters = &descriptor.parameters;
    // F3 Task 1: a call carries **either** one job (`task`) **or** a batch (`tasks`), so the
    // requirement is a choice, not one key. Everything else here is unchanged: a deadline still
    // has a default and is not required.
    assert_eq!(
        parameters["anyOf"],
        json!([{"required": ["task"]}, {"required": ["tasks"]}]),
        "one job or a batch; neither is refused by the parser"
    );
    assert_eq!(
        parameters["properties"]["deadlineMs"]["minimum"],
        json!(1000),
        "a deadline below one second is not a bound on work: {parameters}"
    );
    assert_eq!(
        parameters["properties"]["budget"]["properties"]["wallClockMs"]["minimum"],
        json!(1000)
    );
    assert_eq!(
        parameters["properties"]["budget"]["properties"]["toolSeconds"]["minimum"],
        json!(1)
    );
    assert!(
        descriptor.description.contains("wallClockMs")
            && descriptor.description.contains("toolSeconds"),
        "the model reads the two budgets in the description too: {}",
        descriptor.description
    );
    assert!(
        descriptor.description.contains("failure"),
        "and it is told a limit that runs out is a failure, not a silent stop"
    );
}

#[test]
fn the_three_time_fields_parse_and_a_zero_means_unstated() {
    let root = workspace("parse");
    let ctx = context(&root);

    // Nothing stated: every time field is absent, and the service's defaults apply.
    let call = spawn_call(&json!({"task": "look"}), &ctx).expect("well formed");
    assert_eq!(call.model_requests, 4);
    assert_eq!(call.wall_clock_ms, None);
    assert_eq!(call.tool_seconds, None);
    assert_eq!(call.deadline_ms, None);

    // Stated at the top level and inside the budget.
    let call = spawn_call(
        &json!({
            "task": "look",
            "deadlineMs": 30_000,
            "budget": {"modelRequests": 3, "wallClockMs": 60_000, "toolSeconds": 20}
        }),
        &ctx,
    )
    .expect("well formed");
    assert_eq!(call.model_requests, 3);
    assert_eq!(call.wall_clock_ms, Some(60_000));
    assert_eq!(call.tool_seconds, Some(20));
    assert_eq!(call.deadline_ms, Some(30_000));

    // A zero is "unstated", not "instantly": the service treats it the same way.
    let call = spawn_call(
        &json!({
            "task": "look",
            "deadlineMs": 0,
            "budget": {"modelRequests": 2, "wallClockMs": 0, "toolSeconds": 0}
        }),
        &ctx,
    )
    .expect("well formed");
    assert_eq!(call.wall_clock_ms, None);
    assert_eq!(call.tool_seconds, None);
    assert_eq!(call.deadline_ms, None);

    // The old bare-integer budget still works: a shape that used to parse must keep parsing.
    let call = spawn_call(&json!({"task": "look", "budget": 5}), &ctx).expect("well formed");
    assert_eq!(call.model_requests, 5);

    // And a child that could never call the model is still refused.
    let refused = spawn_call(
        &json!({"task": "look", "budget": {"modelRequests": 0}}),
        &ctx,
    );
    assert!(
        refused.is_err(),
        "a 0-request child is refused, not clamped"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// The answer *lines* are a contract on both sides: the harness's own task-tree view folds the
/// parent's durable tool rows, and `payloadToolResult.summary` is the only durable inline field,
/// so the product parses these three sentences. One test here and one in
/// `tests/test_assistant_task_tree.py` pin the same strings — change one, change both.
#[tokio::test]
async fn the_answer_lines_are_the_shape_the_product_folds() {
    struct Lines;
    impl pet_tools::tasks::TaskControl for Lines {
        fn spawn(
            &self,
            _call: pet_tools::tasks::TaskSpawnCall,
        ) -> pet_kernel::ports::BoxFut<'_, Result<pet_tools::tasks::TaskSpawnReply, String>>
        {
            Box::pin(async {
                Ok(pet_tools::tasks::TaskSpawnReply {
                    task_id: "task:7-0001".to_string(),
                    status: "spawned".to_string(),
                    child_session_id: "session:parent--task7-0001".to_string(),
                    granted_requests: 3,
                    wall_clock_ms: 600_000,
                    tool_time_ms: 300_000,
                    role_id: None,
                })
            })
        }
        fn list(&self, _parent_turn_id: &str) -> serde_json::Value {
            json!({})
        }
        fn read(&self, _task_id: &str) -> Result<serde_json::Value, String> {
            Ok(json!({"taskId": "task:7-0001", "status": "committed", "summary": "did it"}))
        }
        fn cancel(&self, _task_id: &str) -> Result<serde_json::Value, String> {
            Ok(json!({"taskId": "task:7-0001", "cancelRequested": true, "stopped": false}))
        }
        fn finish(
            &self,
            _parent_turn_id: &str,
            _background: bool,
        ) -> pet_kernel::ports::BoxFut<'_, Result<serde_json::Value, String>> {
            Box::pin(async { Ok(json!({})) })
        }
    }
    let root = workspace("lines");
    // `prepare` needs the operation id bound, and the tool tests bind it themselves: the loop
    // does this in production (`prepare` → `execute` for one call).
    let ctx = ToolContext {
        identity: context(&root).identity.with_operation("op-1"),
        ..context(&root)
    };
    let control: std::sync::Arc<dyn pet_tools::tasks::TaskControl> = std::sync::Arc::new(Lines);

    let spawn = pet_tools::tasks::TaskSpawn::new(std::sync::Arc::clone(&control));
    let prepared = spawn
        .prepare(&json!({"task": "look"}), &ctx)
        .expect("well formed");
    let execution = spawn
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.summary,
        "child task:7-0001 is spawned (3 request(s) reserved, 600000 ms wall clock, 300000 ms \
         tool time)"
    );
    let body: serde_json::Value =
        serde_json::from_slice(&execution.output.expect("an answer")).expect("json");
    assert_eq!(body["wallClockMs"], json!(600_000));
    assert_eq!(body["toolTimeMs"], json!(300_000));

    let read = pet_tools::tasks::TaskRead::new(std::sync::Arc::clone(&control));
    let prepared = read
        .prepare(&json!({"taskId": "task:7-0001"}), &ctx)
        .expect("read");
    let execution = read
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(execution.summary, "task task:7-0001: committed");

    let cancel = pet_tools::tasks::TaskCancel::new(std::sync::Arc::clone(&control));
    let prepared = cancel
        .prepare(&json!({"taskId": "task:7-0001"}), &ctx)
        .expect("cancel");
    let execution = cancel.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.summary,
        "task task:7-0001: cancellation requested"
    );

    let _ = std::fs::remove_dir_all(&root);
}
