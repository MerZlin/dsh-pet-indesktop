use std::path::{Path, PathBuf};

use pet_harness::skills_source::StoreSkillState;
use pet_kernel::event::{
    Category, ErrorClass, Outcome, PairState, ToolCallPayload, ToolResultPayload,
};
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};
use pet_store::{NewEvent, Store, StoreOptions};
use pet_tools::skills::{
    SkillRead, SkillScope, SkillSource, SkillState, SkillUpdate, SkillsConfig,
};
use serde_json::{json, Value};

const PROFILE: &str = "profile:skill-state";
const INSTANCE: &str = "instance:skill-state";
const SESSION: &str = "session:skill-state";
const BRANCH: &str = "branch:skill-state";

struct Fixture(PathBuf);

impl Fixture {
    fn new(label: &str) -> Self {
        let root = std::env::temp_dir().join(format!(
            "pet-skill-store-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("test root");
        Self(root)
    }

    fn store(&self) -> Store {
        Store::open(StoreOptions::new(
            self.0.join("store"),
            PROFILE,
            INSTANCE,
            1,
        ))
        .expect("open store")
    }

    fn config(&self) -> SkillsConfig {
        SkillsConfig::for_workspace(&self.0)
            .with_source_root(SkillSource::User, self.0.join("skills"))
    }

    fn write_skill(&self, name: &str) {
        let dir = self.0.join("skills").join(name);
        std::fs::create_dir_all(&dir).expect("skill dir");
        std::fs::write(
            dir.join("SKILL.md"),
            format!("---\nname: {name}\ndescription: Test skill.\n---\nRead me.\n"),
        )
        .expect("write skill");
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        )
        .with_turn("turn:skill-state")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn publish_answer(
    store: &Store,
    ctx: &ToolContext,
    operation: &str,
    arguments: &Value,
    answer: &[u8],
) {
    let tool = SkillUpdate::new(
        SkillsConfig::for_workspace(&ctx.workspace_root),
        StoreSkillState::new(store.clone()).into_state(),
    );
    let descriptor = tool.descriptor();
    let prepared = tool.prepare(arguments, ctx).expect("prepare skill.update");
    let output = store.put_blob(answer).expect("write actual output blob");
    let id = operation
        .strip_prefix("operation:")
        .expect("operation namespace");
    let events = store
        .append_events(vec![
            NewEvent::new(
                format!("event:{id}-call"),
                Category::ToolCall,
                &ctx.identity,
                serde_json::to_value(ToolCallPayload {
                    operation_id: operation.to_string(),
                    tool_name: descriptor.name,
                    tool_implementation_version: descriptor.implementation_version,
                    arguments_digest: prepared.arguments_digest,
                    arguments_ref: None,
                    effect_class: descriptor.effect_class,
                    declared_read_only: Some(descriptor.read_only),
                    declared_concurrent_safe: Some(descriptor.concurrent_safe),
                    timeout_ms: Some(descriptor.timeout_ms),
                    max_output_bytes: Some(descriptor.max_output_bytes),
                    effective_cwd: None,
                    target: prepared.target,
                })
                .expect("call payload"),
            ),
            NewEvent::new(
                format!("event:{id}-result"),
                Category::ToolResult,
                &ctx.identity,
                serde_json::to_value(ToolResultPayload {
                    operation_id: operation.to_string(),
                    outcome: Outcome::Succeeded,
                    pair_state: PairState::Paired,
                    output_digest: Some(output.digest.clone()),
                    output_ref: Some(output),
                    summary: None,
                    exit_code: None,
                    error_class: None,
                    truncated: None,
                    execution_quiescent: Some(true),
                    late_notice: None,
                    media: None,
                    artifacts: None,
                })
                .expect("result payload"),
            ),
        ])
        .expect("append tool records");
    store
        .publish_through(
            SESSION,
            BRANCH,
            events.last().expect("result event").sequence,
        )
        .expect("publish tool records");
}

async fn execute(tool: &dyn Tool, ctx: ToolContext, arguments: Value) -> ToolExecution {
    let prepared = tool.prepare(&arguments, &ctx).expect("prepare tool");
    tool.execute(&prepared, ctx, CancelToken::new()).await
}

async fn assert_switched_off(fixture: &Fixture, reader: &SkillRead, name: &str) {
    let result = execute(
        reader,
        context(&fixture.0, "operation:read"),
        json!({"name": name}),
    )
    .await;
    assert_eq!(
        result.error_class,
        Some(ErrorClass::PermissionDenied),
        "{name}: {:?}, {}",
        result.outcome,
        result.summary
    );
    assert!(
        result.summary.contains("switched off"),
        "{}",
        result.summary
    );
}

#[tokio::test]
async fn large_skill_update_output_keeps_all_switches_off_after_store_reopen() {
    let fixture = Fixture::new("roundtrip");
    let mut disabled: Vec<_> = (0..78)
        .map(|i| format!("skill-{i:03}-{}", "x".repeat(90)))
        .collect();
    disabled.push("zzz-last".to_string());
    for name in disabled
        .iter()
        .map(String::as_str)
        .chain(["changed", "live"])
    {
        fixture.write_skill(name);
    }
    let initial = json!({"disabled": disabled}).to_string();
    assert!(initial.len() > pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES);
    let args = json!({"name": "changed", "enabled": false});
    let (output, state) = {
        let store = fixture.store();
        publish_answer(
            &store,
            &context(&fixture.0, "operation:seed"),
            "operation:seed",
            &args,
            initial.as_bytes(),
        );
        let ctx = context(&fixture.0, "operation:update");
        let update = SkillUpdate::new(
            fixture.config(),
            StoreSkillState::new(store.clone()).into_state(),
        );
        let answer = execute(&update, ctx.clone(), args.clone()).await;
        assert_eq!(answer.outcome, Outcome::Succeeded, "{}", answer.summary);
        let output = answer.output.expect("tool output");
        publish_answer(&store, &ctx, "operation:update", &args, &output);
        (output, answer.details.expect("details")["state"].clone())
    };

    let reopened = fixture.store();
    let reader = SkillRead::new(
        fixture.config(),
        Some(StoreSkillState::new(reopened).into_state()),
    );
    assert_switched_off(&fixture, &reader, "zzz-last").await;
    assert_switched_off(&fixture, &reader, &disabled[77]).await;
    assert_switched_off(&fixture, &reader, "changed").await;
    let live = execute(
        &reader,
        context(&fixture.0, "operation:read-live"),
        json!({"name": "live"}),
    )
    .await;
    assert_eq!(live.outcome, Outcome::Succeeded, "{}", live.summary);
    let output: Value = serde_json::from_slice(&output).expect("state JSON");
    assert!(output.get("omittedDisabled").is_none());
    disabled.push("changed".to_string());
    disabled.sort();
    assert_eq!(output["state"], state);
    assert_eq!(state["disabled"], json!(disabled));
}

#[tokio::test]
async fn legacy_partial_skill_answers_do_not_replace_the_last_complete_snapshot() {
    let fixture = Fixture::new("legacy");
    fixture.write_skill("zzz-last");
    let args = json!({"name": "changed", "enabled": false});
    let fold = |store| {
        StoreSkillState::new(store).state(&SkillScope {
            profile_id: PROFILE.to_string(),
            session_id: SESSION.to_string(),
            branch_id: BRANCH.to_string(),
        })
    };
    {
        let store = fixture.store();
        let partial = br#"{"disabled":["changed"],"omittedDisabled":1}"#;
        publish_answer(
            &store,
            &context(&fixture.0, "operation:full"),
            "operation:full",
            &args,
            br#"{"disabled":["zzz-last"]}"#,
        );
        for (operation, partial) in [
            ("operation:count-only", partial.as_slice()),
            (
                "operation:note-only",
                br#"{"disabled":["changed"],"note":"more disabled skills not listed"}"#.as_slice(),
            ),
        ] {
            publish_answer(
                &store,
                &context(&fixture.0, operation),
                operation,
                &args,
                partial,
            );
            assert_eq!(
                fold(store.clone())
                    .expect("prior complete snapshot")
                    .disabled,
                ["zzz-last"]
            );
        }
    }

    let reader = SkillRead::new(
        fixture.config(),
        Some(StoreSkillState::new(fixture.store()).into_state()),
    );
    assert_switched_off(&fixture, &reader, "zzz-last").await;

    let no_prior = Fixture::new("only-partial");
    let store = no_prior.store();
    publish_answer(
        &store,
        &context(&no_prior.0, "operation:only"),
        "operation:only",
        &args,
        br#"{"disabled":["changed"],"omittedDisabled":1,"note":"more disabled skills not listed"}"#,
    );
    assert!(fold(store)
        .expect_err("unknown switches must not be treated as on")
        .contains("complete"));
}
