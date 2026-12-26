use std::path::{Path, PathBuf};

use pet_harness::skills_source::StoreSkillState;
use pet_kernel::event::{
    Category, ErrorClass, Outcome, PairState, ToolCallPayload, ToolResultPayload,
};
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};
use pet_store::{BranchForkRequest, NewEvent, Store, StoreOptions};
use pet_tools::skills::{
    SkillRead, SkillScope, SkillSource, SkillState, SkillUpdate, SkillsConfig, SkillsState,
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

fn context_on(root: &Path, branch: &str, operation: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            branch,
        )
        .with_turn("turn:skill-state")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn context(root: &Path, operation: &str) -> ToolContext {
    context_on(root, BRANCH, operation)
}

fn fold_state(store: &Store, branch: &str) -> Result<SkillsState, String> {
    StoreSkillState::new(store.clone()).state(&SkillScope {
        profile_id: PROFILE.to_string(),
        session_id: SESSION.to_string(),
        branch_id: branch.to_string(),
    })
}

/// `count` unrelated side-question pairs (started + completed) on the branch: 2 records
/// each, all newer than whatever the test recorded before them.
fn publish_side_questions(store: &Store, branch: &str, count: usize) {
    let identity = Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        branch,
    );
    let mut events = Vec::with_capacity(count * 2);
    for index in 0..count {
        let id = format!("question:side-{index}");
        for (category, status) in [
            (Category::SideQuestionStarted, "started"),
            (Category::SideQuestionCompleted, "completed"),
        ] {
            events.push(NewEvent::new(
                format!("event:side-{index}-{status}"),
                category,
                &identity,
                json!({
                    "sideQuestionId": id,
                    "questionPreview": "unrelated side question",
                    "status": status,
                    "cache": {
                        "usedSnapshot": false,
                        "sourceTurnId": null,
                        "cacheReadTokens": null,
                        "cacheWriteTokens": null,
                    },
                    "durationMs": 1,
                }),
            ));
        }
    }
    let written = store
        .append_events(events)
        .expect("append unrelated side-question records");
    store
        .publish_through(
            SESSION,
            branch,
            written.last().expect("side-question record").sequence,
        )
        .expect("publish unrelated side-question records");
}

fn publish_other_tool_pairs(store: &Store, ctx: &ToolContext, count: usize) {
    let mut events = Vec::with_capacity(count * 2);
    for index in 0..count {
        let operation = format!("operation:other-{index}");
        let identity = ctx.identity.with_operation(&operation);
        events.push(NewEvent::new(
            format!("event:other-{index}-call"),
            Category::ToolCall,
            &identity,
            json!({
                "operationId": operation,
                "toolName": "fs.read",
                "toolImplementationVersion": "1",
                "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                "effectClass": "read",
                "target": {"targetKind": "file", "normalizedTarget": "notes.md"},
            }),
        ));
        events.push(NewEvent::new(
            format!("event:other-{index}-result"),
            Category::ToolResult,
            &identity,
            json!({
                "operationId": operation,
                "outcome": "succeeded",
                "pairState": "paired",
                "summary": "unrelated tool output",
            }),
        ));
    }
    let written = store
        .append_events(events)
        .expect("append unrelated tool records");
    store
        .publish_through(
            &ctx.identity.session_id,
            &ctx.identity.branch_id,
            written.last().expect("tool record").sequence,
        )
        .expect("publish unrelated tool records");
}

fn publish_user_intent(store: &Store, ctx: &ToolContext, event_id: &str) {
    let written = store
        .append_events(vec![NewEvent::new(
            event_id.to_string(),
            Category::UserIntent,
            &ctx.identity,
            json!({
                "submissionId": format!("submission:{event_id}"),
                "acceptanceReceiptRef": format!("receipt:{event_id}"),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": pet_kernel::canonical::payload_digest(
                    &json!({"text": event_id})
                )
                .expect("intent digest"),
                "canonicalizationVersion": "g1-cjson-v1",
            }),
        )])
        .expect("append user intent");
    store
        .publish_through(
            &ctx.identity.session_id,
            &ctx.identity.branch_id,
            written[0].sequence,
        )
        .expect("publish user intent");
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
                    tool_name: None,
                    target: None,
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
                    plan_revision: None,
                })
                .expect("result payload"),
            ),
        ])
        .expect("append tool records");
    store
        .publish_through(
            &ctx.identity.session_id,
            &ctx.identity.branch_id,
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

#[tokio::test]
async fn unrelated_event_flood_does_not_displace_the_latest_complete_skill_update() {
    let fixture = Fixture::new("flood");
    for name in ["alpha", "beta", "live"] {
        fixture.write_skill(name);
    }
    let store = fixture.store();
    publish_answer(
        &store,
        &context(&fixture.0, "operation:first"),
        "operation:first",
        &json!({"name": "alpha", "enabled": false}),
        br#"{"disabled":["alpha"]}"#,
    );
    publish_answer(
        &store,
        &context(&fixture.0, "operation:second"),
        "operation:second",
        &json!({"name": "beta", "enabled": false}),
        br#"{"disabled":["alpha","beta"]}"#,
    );
    publish_side_questions(&store, BRANCH, 256);

    let state = fold_state(&store, BRANCH).expect("the latest complete snapshot");
    assert_eq!(state.disabled, ["alpha", "beta"], "{state:?}");
    assert!(
        state.source.contains("event:second-result"),
        "the answer names the snapshot it came from: {state:?}"
    );
    assert!(
        !state.scan_truncated,
        "a complete snapshot inside the bounded category scan is authoritative: {state:?}"
    );
    assert!(
        state.scanned_events <= 4,
        "only the four visible tool records name or carry the skill snapshot, not the 512 \
         unrelated side-question events: {state:?}"
    );

    let reader = SkillRead::new(
        fixture.config(),
        Some(StoreSkillState::new(store).into_state()),
    );
    assert_switched_off(&fixture, &reader, "beta").await;
    let live = execute(
        &reader,
        context(&fixture.0, "operation:read-live"),
        json!({"name": "live"}),
    )
    .await;
    assert_eq!(live.outcome, Outcome::Succeeded, "{}", live.summary);
}

#[tokio::test]
async fn partial_skill_update_records_are_never_mistaken_for_complete_or_absent_state() {
    let complete_then_partial = Fixture::new("partial-flood");
    complete_then_partial.write_skill("alpha");
    complete_then_partial.write_skill("beta");
    let store = complete_then_partial.store();
    publish_answer(
        &store,
        &context(&complete_then_partial.0, "operation:complete"),
        "operation:complete",
        &json!({"name": "alpha", "enabled": false}),
        br#"{"disabled":["alpha"]}"#,
    );
    publish_answer(
        &store,
        &context(&complete_then_partial.0, "operation:partial"),
        "operation:partial",
        &json!({"name": "beta", "enabled": false}),
        br#"{"disabled":["alpha","beta"],"omittedDisabled":1,"note":"more disabled skills not listed"}"#,
    );
    publish_side_questions(&store, BRANCH, 256);

    let prior = fold_state(&store, BRANCH).expect("the prior complete snapshot remains usable");
    assert_eq!(prior.disabled, ["alpha"], "{prior:?}");
    assert!(prior.source.contains("event:complete-result"), "{prior:?}");
    assert!(!prior.scan_truncated, "{prior:?}");

    let only_partial = Fixture::new("partial-only-flood");
    only_partial.write_skill("alpha");
    let store = only_partial.store();
    publish_answer(
        &store,
        &context(&only_partial.0, "operation:only-partial"),
        "operation:only-partial",
        &json!({"name": "alpha", "enabled": false}),
        br#"{"disabled":["alpha"],"omittedDisabled":1,"note":"more disabled skills not listed"}"#,
    );
    publish_side_questions(&store, BRANCH, 256);

    let error = fold_state(&store, BRANCH)
        .expect_err("a partial list with no complete snapshot cannot answer as empty");
    assert!(error.contains("partial"), "{error}");
    assert!(error.contains("complete"), "{error}");
    assert!(error.contains("event:only-partial-result"), "{error}");
}

#[tokio::test]
async fn no_skill_update_record_is_an_empty_state_without_a_truncated_scan() {
    let fixture = Fixture::new("no-record");
    let store = fixture.store();
    let empty = fold_state(&store, BRANCH).expect("fresh branch");
    assert!(empty.disabled.is_empty(), "{empty:?}");
    assert!(empty.source.contains("no skill.update record"), "{empty:?}");
    assert_eq!(empty.scanned_events, 0, "{empty:?}");
    assert!(!empty.scan_truncated, "{empty:?}");

    publish_side_questions(&store, BRANCH, 256);
    let flooded = fold_state(&store, BRANCH).expect("still no skill.update record");
    assert!(flooded.disabled.is_empty(), "{flooded:?}");
    assert!(
        flooded.source.contains("no skill.update record"),
        "{flooded:?}"
    );
    assert_eq!(flooded.scanned_events, 0, "{flooded:?}");
    assert!(
        !flooded.scan_truncated,
        "unrelated events are not a reason to doubt a proven absence: {flooded:?}"
    );
}

#[tokio::test]
async fn fork_and_history_clear_bound_the_visible_skill_state() {
    let fixture = Fixture::new("fork-clear");
    for name in ["alpha", "beta", "live"] {
        fixture.write_skill(name);
    }
    let child = "branch:skill-state-child";
    let store = fixture.store();
    let parent_ctx = context(&fixture.0, "operation:before-fork");
    publish_answer(
        &store,
        &parent_ctx,
        "operation:before-fork",
        &json!({"name": "alpha", "enabled": false}),
        br#"{"disabled":["alpha"]}"#,
    );
    publish_user_intent(&store, &parent_ctx, "event:fork-anchor");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &parent_ctx.identity,
            "event:fork-declaration",
            child,
            "turn:skill-state",
            "event:fork-anchor",
        ))
        .expect("fork declaration");

    let parent_after = context_on(&fixture.0, BRANCH, "operation:after-fork");
    publish_answer(
        &store,
        &parent_after,
        "operation:after-fork",
        &json!({"name": "beta", "enabled": false}),
        br#"{"disabled":["alpha","beta"]}"#,
    );

    let child_state = fold_state(&store, child).expect("inherited pre-cut snapshot");
    assert_eq!(
        child_state.disabled,
        ["alpha"],
        "a forked branch inherits the parent's snapshot in front of the cut, not the parent's \
         later decisions: {child_state:?}"
    );
    assert!(
        child_state.source.contains("event:before-fork-result"),
        "{child_state:?}"
    );
    assert!(!child_state.scan_truncated, "{child_state:?}");
    let parent_state = fold_state(&store, BRANCH).expect("parent snapshot");
    assert_eq!(parent_state.disabled, ["alpha", "beta"], "{parent_state:?}");

    let other_branch = fold_state(&store, "branch:unrelated").expect("unrelated branch");
    assert!(other_branch.disabled.is_empty(), "{other_branch:?}");
    assert!(
        other_branch.source.contains("no skill.update record"),
        "{other_branch:?}"
    );

    let update = SkillUpdate::new(
        fixture.config(),
        StoreSkillState::new(store.clone()).into_state(),
    );
    let child_ctx = context_on(&fixture.0, child, "operation:child");
    let answer = execute(
        &update,
        child_ctx.clone(),
        json!({"name": "beta", "enabled": false}),
    )
    .await;
    assert_eq!(answer.outcome, Outcome::Succeeded, "{}", answer.summary);
    let output = answer.output.expect("state answer");
    publish_answer(
        &store,
        &child_ctx,
        "operation:child",
        &json!({"name": "beta", "enabled": false}),
        &output,
    );
    let updated = fold_state(&store, child).expect("child's own snapshot");
    assert_eq!(updated.disabled, ["alpha", "beta"], "{updated:?}");
    assert!(updated.source.contains("event:child-result"), "{updated:?}");

    store
        .invalidate_history_memory(&parent_ctx.identity, "clear")
        .expect("clear history");
    for branch in [BRANCH, child] {
        let cleared = fold_state(&store, branch).expect("cleared history has no visible record");
        assert!(
            cleared.disabled.is_empty(),
            "a cleared record is not visible on {branch}: {cleared:?}"
        );
        assert!(
            cleared.source.contains("no skill.update record"),
            "{cleared:?}"
        );
        assert!(!cleared.scan_truncated, "{cleared:?}");
    }

    let fresh_ctx = context_on(&fixture.0, BRANCH, "operation:after-clear");
    publish_answer(
        &store,
        &fresh_ctx,
        "operation:after-clear",
        &json!({"name": "live", "enabled": false}),
        br#"{"disabled":["live"]}"#,
    );
    let fresh = fold_state(&store, BRANCH).expect("post-clear snapshot");
    assert_eq!(fresh.disabled, ["live"], "{fresh:?}");
    assert!(
        fresh.source.contains("event:after-clear-result"),
        "{fresh:?}"
    );
}

#[tokio::test]
async fn older_complete_snapshot_is_found_after_more_than_one_page_of_tool_records() {
    let fixture = Fixture::new("page-boundary");
    fixture.write_skill("alpha");
    let store = fixture.store();
    let ctx = context(&fixture.0, "operation:before-page-flood");
    publish_answer(
        &store,
        &ctx,
        "operation:before-page-flood",
        &json!({"name": "alpha", "enabled": false}),
        br#"{"disabled":["alpha"]}"#,
    );
    publish_other_tool_pairs(&store, &ctx, 300);

    let state = fold_state(&store, BRANCH).expect("the complete snapshot behind the tool storm");
    assert_eq!(state.disabled, ["alpha"], "{state:?}");
    assert!(
        state.source.contains("event:before-page-flood-result"),
        "{state:?}"
    );
    assert!(
        state.scanned_events > pet_harness::skills_source::SKILL_STATE_SCAN_EVENTS,
        "the fold walked past one page instead of treating it as the whole log: {state:?}"
    );
    assert!(!state.scan_truncated, "{state:?}");
}
