//! Plan history folding, revision derivation and live-block construction.

use crate::LoopError;
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::Identity;
use pet_tools::{apply_plan_update, Plan, PlanRevision, PLAN_TOOL};
use serde_json::Value;

/// The effective plan a history states: its newest snapshot at its newest revision.
///
/// Both turn-start recovery and `plan.update` fold through this one function, so the checks
/// and revision the reviewer/checkpoint see cannot disagree with the next update. Only the
/// newest plan snapshot's blob is read: the fold has always been last-snapshot-wins, and
/// reading every earlier blob on every turn start scales with the whole branch history.
fn effective_plan_from_history(
    store: &pet_store::Store,
    history: &[EventEnvelope],
) -> Result<(Plan, u64), String> {
    let plan_operations: std::collections::BTreeSet<String> = history
        .iter()
        .filter(|event| {
            event.category == Category::ToolCall && event.payload["toolName"] == PLAN_TOOL
        })
        .filter_map(|event| event.payload["operationId"].as_str().map(str::to_owned))
        .collect();
    let latest_snapshot = history
        .iter()
        .rev()
        .filter(|event| event.category == Category::ToolResult)
        .find_map(|event| {
            let operation = event.identity.operation_id.as_ref()?;
            if !plan_operations.contains(operation) {
                return None;
            }
            event
                .payload
                .pointer("/outputRef/digest")
                .and_then(Value::as_str)
                .map(str::to_owned)
        });
    let mut plan = match latest_snapshot {
        Some(digest) => {
            let bytes = store.get_blob(&digest).map_err(|error| error.to_string())?;
            let snapshot = String::from_utf8(bytes).map_err(|error| error.to_string())?;
            Plan::latest([snapshot.as_str()])
                .map_err(|error| error.to_string())?
                .unwrap_or_default()
        }
        None => Plan::default(),
    };
    let revision = history
        .iter()
        .rev()
        .find(|event| event.category == Category::PlanRevision)
        .and_then(|event| event.payload["revision"].as_u64())
        .unwrap_or_else(|| plan.revision());
    plan.revision = Some(revision);
    Ok((plan, revision))
}

pub(super) fn current_plan_from_history(
    store: &pet_store::Store,
    identity: &Identity,
) -> Result<(Plan, u64), String> {
    // The writer's history is the lineage through the fork cut plus this branch's own durable
    // records: the same source `plan.update` derives its base revision from. A parent update
    // after the cut is not in this child's lineage.
    let history = store
        .writer_history_events(&identity.session_id, &identity.branch_id)
        .map_err(|error| error.to_string())?;
    effective_plan_from_history(store, &history)
}

/// Derives the effective next plan and its revision from one `plan.update` call and the
/// branch's history.
///
/// The effective snapshot is produced by [`apply_plan_update`] against the last plan the log
/// holds, so omitting `deliveryChecks` keeps the checks already on record, `[]` clears them,
/// and a full array replaces them. The same effective plan feeds the stored blob, the
/// revision digest, the live block and compaction.
pub(super) fn plan_revision_from_history(
    store: &pet_store::Store,
    history: &[EventEnvelope],
    arguments: &Value,
    identity: &Identity,
) -> Result<(PlanRevision, Plan), String> {
    let (prior, _) = effective_plan_from_history(store, history)?;
    let next = apply_plan_update(arguments, &prior).map_err(|error| error.message)?;
    let plan_id = format!("plan:{}/{}", identity.session_id, identity.branch_id);
    let mut revision = PlanRevision::between(plan_id, &prior, &next);
    revision.created_by_turn = identity.turn_id.clone();
    Ok((revision, next))
}

/// The live block one plan update writes, decided against the previous version of the key.
pub(super) fn plan_live_block_for(
    store: &pet_store::Store,
    plan: &Plan,
    revision: &PlanRevision,
    identity: &Identity,
) -> Result<Option<Value>, LoopError> {
    let events = store.writer_history_events(&identity.session_id, &identity.branch_id)?;
    let previous = pet_context::LiveBlocks::from_events(&events)
        .get(pet_context::LIVE_KEY_PLAN)
        .cloned();
    let key = pet_context::LIVE_KEY_PLAN.to_string();
    let next = match plan.live_block_value(revision) {
        Some(value) => match previous {
            Some(block) if !block.retired && block.value == value => return Ok(None),
            Some(block) => pet_context::LiveContextBlock {
                key,
                value,
                // The block's own record is its provenance; the reader fills this from the
                // envelope it wrote, so the writer has no id to state yet.
                source_event_id: String::new(),
                source_sequence: 0,
                revision: block.revision.saturating_add(1),
                retired: false,
            },
            None => pet_context::LiveContextBlock {
                key,
                value,
                source_event_id: String::new(),
                source_sequence: 0,
                revision: 1,
                retired: false,
            },
        },
        None => match previous {
            Some(block) if !block.retired => pet_context::LiveContextBlock {
                key,
                value: String::new(),
                source_event_id: String::new(),
                source_sequence: 0,
                revision: block.revision.saturating_add(1),
                retired: true,
            },
            _ => return Ok(None),
        },
    };
    Ok(Some(next.payload()))
}

#[cfg(test)]
mod plan_fork_tests {
    use super::plan_live_block_for;
    use pet_kernel::event::Category;
    use pet_kernel::time::now_epoch_millis;
    use pet_kernel::Identity;
    use pet_store::{BranchForkRequest, NewEvent, Store, StoreOptions};
    use pet_tools::{Plan, PlanRevision};
    use serde_json::json;

    fn fork_store(label: &str) -> (Store, Identity, Identity) {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-plan-fork-{label}-{}-{}",
            std::process::id(),
            now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let store = Store::open(StoreOptions::new(&root, "profile:test", "instance:test", 1))
            .expect("store opens");
        let session = format!("session:{label}");
        let parent = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            &session,
            "branch:parent",
        )
        .with_turn("turn:parent");
        let anchor_id = "event:anchor";
        store
            .append_events(vec![
                NewEvent::new(
                    "event:parent-plan",
                    Category::LiveContextBlock,
                    &parent,
                    json!({
                        "key": pet_context::LIVE_KEY_PLAN,
                        "value": "plan snapshot parent\n1. [pending] parent step",
                        "revision": 2,
                        "retired": false,
                    }),
                ),
                NewEvent::new(
                    anchor_id,
                    Category::UserIntent,
                    &parent,
                    json!({
                        "submissionId": "submission:anchor",
                        "acceptanceReceiptRef": "receipt:anchor",
                        "intentKind": "user_message",
                        "sourceKind": "cli",
                        "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                        "canonicalizationVersion": "g1-cjson-v1",
                    }),
                ),
            ])
            .expect("parent events");
        let through = store
            .durable_high_watermark(&session, "branch:parent")
            .expect("watermark");
        store
            .publish_through(&session, "branch:parent", through)
            .expect("publish");
        let child = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            &session,
            "branch:child",
        )
        .with_turn("turn:child");
        store
            .record_branch_fork(BranchForkRequest::recall(
                &parent,
                "event:fork",
                "branch:child",
                "turn:parent",
                anchor_id,
            ))
            .expect("fork");
        (store, parent, child)
    }

    fn append_block(
        store: &Store,
        identity: &Identity,
        event_id: &str,
        payload: &serde_json::Value,
    ) {
        store
            .append_events(vec![NewEvent::new(
                event_id,
                Category::LiveContextBlock,
                identity,
                payload.clone(),
            )])
            .expect("append block");
        let through = store
            .durable_high_watermark(&identity.session_id, &identity.branch_id)
            .expect("watermark");
        store
            .publish_through(&identity.session_id, &identity.branch_id, through)
            .expect("publish");
    }

    /// The plan update and clear on a forked child read the parent's newest revision as their
    /// previous version, so the child supersedes it and clearing retires it.
    #[test]
    fn a_forked_plan_update_and_clear_read_the_lineage_previous_block() {
        let (store, _parent, child) = fork_store("update-clear");
        let next = Plan::parse(r#"{"items":[{"id":"c1","text":"child step","status":"pending"}]}"#)
            .expect("plan parses");
        let revision = PlanRevision::between("plan:test/branch:child", &Plan::default(), &next);
        let update = plan_live_block_for(&store, &next, &revision, &child)
            .expect("block")
            .expect("the child writes a newer block");
        assert!(
            !update["retired"].as_bool().unwrap_or(false),
            "an update is not retired: {update}"
        );
        assert_eq!(
            update["revision"], 3,
            "the child bumps past the inherited revision 2: {update}"
        );
        assert!(update["value"]
            .as_str()
            .is_some_and(|value| value.contains("child step")));
        append_block(&store, &child, "event:child-plan", &update);

        let cleared = plan_live_block_for(&store, &Plan::default(), &revision, &child)
            .expect("block")
            .expect("clearing the plan writes a retirement");
        assert_eq!(cleared["retired"], json!(true), "{cleared}");
        assert_eq!(
            cleared["revision"], 4,
            "retirement bumps past the child's revision 3: {cleared}"
        );
        append_block(&store, &child, "event:child-plan-retire", &cleared);
        assert_eq!(
            plan_live_block_for(&store, &Plan::default(), &revision, &child).expect("block"),
            None,
            "retiring an already retired plan writes nothing"
        );
    }

    /// Clearing a plan inherited from the parent on a child branch retires it instead of
    /// finding no leaf record and writing nothing.
    #[test]
    fn clearing_an_inherited_plan_on_a_fork_writes_a_retirement() {
        let (store, _parent, child) = fork_store("direct-clear");
        let revision =
            PlanRevision::between("plan:test/branch:child", &Plan::default(), &Plan::default());
        let cleared = plan_live_block_for(&store, &Plan::default(), &revision, &child)
            .expect("block")
            .expect("the inherited plan is retired on the child");
        assert_eq!(cleared["retired"], json!(true), "{cleared}");
        assert_eq!(
            cleared["revision"], 3,
            "retirement bumps past the inherited revision 2: {cleared}"
        );
    }
}

#[cfg(test)]
mod plan_merge_tests {
    use super::super::tool_call::rewrite_plan_update_snapshot;
    use super::{plan_live_block_for, plan_revision_from_history};
    use pet_kernel::event::{Category, EVENTS_SCHEMA_VERSION};
    use pet_kernel::time::{now_epoch_millis, now_rfc3339_millis};
    use pet_kernel::{EventEnvelope, FsyncScope, Identity, Watermark};
    use pet_store::{Store, StoreOptions};
    use pet_tools::Plan;
    use serde_json::{json, Value};

    fn temp_store(label: &str) -> Store {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-plan-merge-{label}-{}-{}",
            std::process::id(),
            now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        Store::open(StoreOptions::new(&root, "profile:test", "instance:test", 1))
            .expect("store opens")
    }

    fn envelope(
        event_id: &str,
        category: Category,
        identity: &Identity,
        sequence: u64,
        payload: Value,
    ) -> EventEnvelope {
        let recorded_at = now_rfc3339_millis();
        EventEnvelope {
            event_id: event_id.to_string(),
            schema_version: EVENTS_SCHEMA_VERSION.to_string(),
            category,
            identity: identity.clone(),
            sequence,
            watermark: Watermark::durable(
                &recorded_at,
                "transaction:test",
                FsyncScope::ProcessKill,
            ),
            recorded_at,
            payload,
        }
    }

    fn seeded_history(store: &Store, identity: &Identity, snapshot: &Value) -> Vec<EventEnvelope> {
        // A plain write on purpose: these envelopes are never appended, so no record ever names
        // the digest — `plan_revision_from_history` reads the bytes through the same `Store`
        // handle in this test. There is no commit for a claim to bridge.
        let blob = store
            .put_blob(&serde_json::to_vec_pretty(snapshot).expect("snapshot json"))
            .expect("blob lands");
        let operation = "operation:plan:1";
        vec![
            envelope(
                "event:plan-call-1",
                Category::ToolCall,
                identity,
                1,
                json!({"toolName": "plan.update", "operationId": operation}),
            ),
            envelope(
                "event:plan-result-1",
                Category::ToolResult,
                &identity.with_operation(operation),
                2,
                json!({"outputRef": {"digest": blob.digest}}),
            ),
            envelope(
                "event:plan-revision-1",
                Category::PlanRevision,
                identity,
                3,
                json!({
                    "planId": "plan:session:preserve/branch:main",
                    "revision": 1,
                    "baseRevision": 0,
                    "snapshotDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                    "changed": true,
                    "removedIds": [],
                    "replacedIds": [],
                }),
            ),
        ]
    }

    #[test]
    fn an_items_only_update_keeps_prior_checks_and_clears_only_on_explicit_empty() {
        let store = temp_store("preserve");
        let identity = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            "session:preserve",
            "branch:main",
        )
        .with_turn("turn:2");
        let prior_snapshot = json!({
            "items": [{"id": "a", "text": "work", "status": "pending"}],
            "deliveryChecks": [
                {"id": "result", "requirement": "artifact exists", "required": true, "status": "addressed", "evidence": "re-read out.txt"},
                {"id": "polish", "requirement": "extra glossary", "required": false, "status": "pending"},
            ],
            "limits": {"maxItems": 50, "maxItemChars": 400, "maxIdChars": 64},
        });
        let history = seeded_history(&store, &identity, &prior_snapshot);

        let omitted_arguments = json!({
            "items": [{"id": "a", "text": "work", "status": "completed"}],
        });
        let (revision, next) =
            plan_revision_from_history(&store, &history, &omitted_arguments, &identity)
                .expect("omitted checks merge");
        assert_eq!(next.items[0].status, pet_tools::PlanStatus::Completed);
        assert_eq!(
            next.delivery_checks.len(),
            2,
            "omitting deliveryChecks keeps the checks on record"
        );
        assert_eq!(
            next.delivery_checks[0].evidence.as_deref(),
            Some("re-read out.txt")
        );
        assert!(revision.changed);
        assert_eq!(revision.revision, 2);
        assert_eq!(revision.base_revision, 1);

        // The stored snapshot (revision rewritten), the live block and a fold over the log all
        // read the same effective checks.
        let mut stored_value = next.to_value();
        let (bytes, _) =
            rewrite_plan_update_snapshot(&mut stored_value, &revision).expect("revision rewrite");
        let stored_text = String::from_utf8(bytes).expect("snapshot is UTF-8");
        let recovered = Plan::latest([stored_text.as_str()])
            .expect("log fold")
            .expect("stored snapshot");
        assert_eq!(recovered.revision(), 2);
        assert_eq!(recovered.delivery_checks, next.delivery_checks);
        assert!(
            recovered.summary().contains("delivery check"),
            "the recovered plan summary keeps the checks: {}",
            recovered.summary()
        );
        let block = plan_live_block_for(&store, &next, &revision, &identity)
            .expect("live block")
            .expect("a plan with checks writes a block");
        let block_text = block["value"].as_str().expect("block value");
        assert!(block_text.contains("artifact exists"), "{block_text}");
        assert!(block_text.contains("extra glossary"), "{block_text}");

        let cleared_arguments = json!({
            "items": [{"id": "a", "text": "work", "status": "completed"}],
            "deliveryChecks": [],
        });
        let (cleared_revision, cleared) =
            plan_revision_from_history(&store, &history, &cleared_arguments, &identity)
                .expect("explicit clear");
        assert!(cleared.delivery_checks.is_empty(), "[] clears the checks");
        assert!(
            cleared.to_value().get("deliveryChecks").is_none(),
            "a cleared list stays out of the snapshot"
        );
        assert!(cleared_revision.changed);
        assert_ne!(cleared_revision.snapshot_digest, revision.snapshot_digest);

        let replaced_arguments = json!({
            "items": [{"id": "a", "text": "work", "status": "completed"}],
            "deliveryChecks": [
                {"id": "new", "requirement": "new result", "status": "pending"},
            ],
        });
        let (_, replaced) =
            plan_revision_from_history(&store, &history, &replaced_arguments, &identity)
                .expect("full replacement");
        assert_eq!(replaced.delivery_checks.len(), 1);
        assert_eq!(replaced.delivery_checks[0].id, "new");
    }
}

#[cfg(test)]
mod plan_recovery_tests {
    use super::{current_plan_from_history, plan_revision_from_history};
    use pet_kernel::event::Category;
    use pet_kernel::time::now_epoch_millis;
    use pet_kernel::Identity;
    use pet_store::{BranchForkRequest, NewEvent, Store, StoreOptions};
    use serde_json::{json, Value};

    const DIGEST: &str = "sha256:0000000000000000000000000000000000000000000000000000000000000000";

    fn temp_root(label: &str) -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-plan-recovery-{label}-{}-{}",
            std::process::id(),
            now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        root
    }

    fn open(root: &std::path::Path) -> Store {
        Store::open(StoreOptions::new(root, "profile:test", "instance:test", 1))
            .expect("store opens")
    }

    fn publish_all(store: &Store, identity: &Identity) {
        let through = store
            .durable_high_watermark(&identity.session_id, &identity.branch_id)
            .expect("watermark");
        store
            .publish_through(&identity.session_id, &identity.branch_id, through)
            .expect("publish");
    }

    fn append_plan_snapshot(
        store: &Store,
        identity: &Identity,
        label: &str,
        snapshot: Value,
        revision: u64,
    ) -> String {
        // The three events below name this digest, so the claim lasts exactly until their append.
        let put = store
            .put_blob_owned(&serde_json::to_vec(&snapshot).expect("snapshot json"))
            .expect("blob lands");
        let blob = put.reference().clone();
        let operation = format!("operation:plan-{label}");
        let call = NewEvent::new(
            format!("event:call-{label}"),
            Category::ToolCall,
            identity,
            json!({
                "operationId": operation,
                "toolName": "plan.update",
                "toolImplementationVersion": "1",
                "argumentsDigest": DIGEST,
                "effectClass": "read",
                "target": {"targetKind": "unknown"},
            }),
        );
        let result = NewEvent::new(
            format!("event:result-{label}"),
            Category::ToolResult,
            &identity.with_operation(&operation),
            json!({
                "operationId": operation,
                "outcome": "succeeded",
                "pairState": "paired",
                "outputRef": blob,
            }),
        );
        let revision_event = NewEvent::new(
            format!("event:revision-{label}"),
            Category::PlanRevision,
            identity,
            json!({
                "planId": format!("plan:{}/{}", identity.session_id, identity.branch_id),
                "revision": revision,
                "baseRevision": revision.saturating_sub(1),
                "snapshotDigest": blob.digest,
                "changed": true,
                "removedIds": [],
                "replacedIds": [],
            }),
        );
        store
            .append_events(vec![call, result, revision_event])
            .expect("plan events append");
        put.adopt();
        blob.digest
    }

    fn append_anchor(store: &Store, identity: &Identity) {
        store
            .append_events(vec![NewEvent::new(
                "event:anchor",
                Category::UserIntent,
                identity,
                json!({
                    "submissionId": "submission:anchor",
                    "acceptanceReceiptRef": "receipt:anchor",
                    "intentKind": "user_message",
                    "sourceKind": "cli",
                    "payloadDigest": DIGEST,
                    "canonicalizationVersion": "g1-cjson-v1",
                }),
            )])
            .expect("anchor appends");
    }

    fn d1_checks() -> Value {
        json!([{
            "id": "D1",
            "requirement": "deliver report.md",
            "required": true,
            "status": "pending",
        }])
    }

    /// The child branch's recovery reads the same lineage `plan.update` writes against: the
    /// inherited D1 from before the fork, never the parent's post-cut D2, then the child's
    /// items-only snapshot, then its explicit clear across a restart. Older snapshot blobs are
    /// removed before the assertions so reading any of them (instead of only the newest) fails.
    #[test]
    fn forked_child_recovery_inherits_parent_plan_and_reads_only_the_latest_snapshot() {
        let root = temp_root("fork-lineage");
        let store = open(&root);
        let session = "session:fork-lineage";
        let parent = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            session,
            "branch:parent",
        )
        .with_turn("turn:parent");
        let child = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            session,
            "branch:child",
        )
        .with_turn("turn:child");

        let old_digest = append_plan_snapshot(
            &store,
            &parent,
            "parent-d1",
            json!({
                "items": [{"id": "a", "text": "work", "status": "pending"}],
                "deliveryChecks": d1_checks(),
                "revision": 1,
            }),
            1,
        );
        append_anchor(&store, &parent);
        publish_all(&store, &parent);
        store
            .record_branch_fork(BranchForkRequest::recall(
                &parent,
                "event:fork",
                "branch:child",
                "turn:parent",
                "event:anchor",
            ))
            .expect("fork");

        // A parent update after the fork cut is on the parent branch, not the child's lineage.
        append_plan_snapshot(
            &store,
            &parent,
            "parent-d2",
            json!({
                "items": [{"id": "a", "text": "work", "status": "completed"}],
                "deliveryChecks": [{
                    "id": "D2",
                    "requirement": "post-fork parent requirement",
                    "required": true,
                    "status": "pending",
                }],
                "revision": 2,
            }),
            2,
        );
        publish_all(&store, &parent);

        let (plan, revision) =
            current_plan_from_history(&store, &child).expect("child plan recovers");
        assert_eq!(
            revision, 1,
            "the inherited plan's revision is the parent's pre-cut revision"
        );
        assert_eq!(plan.delivery_checks.len(), 1, "{plan:?}");
        assert_eq!(plan.delivery_checks[0].id, "D1", "{plan:?}");
        assert_eq!(plan.delivery_checks[0].requirement, "deliver report.md");

        // An items-only update on the child derives from the same inherited plan.
        let history = store
            .writer_history_events(session, "branch:child")
            .expect("child writer history");
        let arguments =
            json!({"items": [{"id": "b", "text": "child work", "status": "in_progress"}]});
        let (next_revision, next) =
            plan_revision_from_history(&store, &history, &arguments, &child)
                .expect("items-only update derives");
        assert_eq!(next_revision.revision, 2);
        assert_eq!(next_revision.base_revision, 1);
        assert_eq!(
            next.delivery_checks.len(),
            1,
            "items-only keeps the inherited check"
        );
        assert_eq!(next.delivery_checks[0].id, "D1");

        append_plan_snapshot(
            &store,
            &child,
            "child-items",
            json!({
                "items": [{"id": "b", "text": "child work", "status": "in_progress"}],
                "deliveryChecks": d1_checks(),
                "revision": 2,
            }),
            2,
        );
        assert!(
            store.blobs().remove(&old_digest).expect("old blob removal"),
            "the older snapshot blob is removed on purpose"
        );
        publish_all(&store, &child);

        let (plan, revision) =
            current_plan_from_history(&store, &child).expect("latest snapshot reads alone");
        assert_eq!(revision, 2);
        assert_eq!(plan.items[0].id, "b");
        assert_eq!(plan.delivery_checks[0].id, "D1");

        append_plan_snapshot(
            &store,
            &child,
            "child-clear",
            json!({
                "items": [{"id": "b", "text": "child work", "status": "in_progress"}],
                "revision": 3,
            }),
            3,
        );
        publish_all(&store, &child);
        drop(store);

        let reopened = open(&root);
        let (plan, revision) =
            current_plan_from_history(&reopened, &child).expect("restart recovery");
        assert_eq!(
            revision, 3,
            "the explicit clear's revision survives a restart"
        );
        assert!(
            plan.delivery_checks.is_empty(),
            "the explicit clear survives a restart: {plan:?}"
        );
        assert_eq!(plan.items.len(), 1);
        drop(reopened);
        let _ = std::fs::remove_dir_all(root);
    }
}
