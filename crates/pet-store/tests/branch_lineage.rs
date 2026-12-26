//! Fork-chain boundaries, over the real store.
//!
//! Two facts are pinned here:
//!
//! * the lineage walker's depth cap is a cap on **edges that exist**. A chain of
//!   [`MAX_LINEAGE_DEPTH`] forks is legal and must read; one edge past the cap must be
//!   refused, not silently truncated — the walk must ask whether the next edge exists
//!   before it counts the chain as too deep.
//! * the branch-lane projection resolves the same fork cut as [`Store::canonical_history`]:
//!   a parent lane record at or below the cut is inherited, one above it is not, and the
//!   child's own lane records follow.

use std::path::{Path, PathBuf};

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_store::{
    BranchForkRequest, HistoryPage, NewEvent, Store, StoreError, StoreOptions, MAX_LINEAGE_DEPTH,
};
use serde_json::json;

const WORKSPACE: &str = "workspace:branch-lineage";
const PERSONA: &str = "assistant";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-store-branch-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens")
}

fn identity(session: &str, branch: &str) -> Identity {
    Identity::new(
        "profile:test",
        "instance:writer",
        1,
        "backend:local-harness",
        session,
        branch,
    )
}

fn intent(store: &Store, identity: &Identity, name: &str) -> String {
    let event_id = format!("event:{name}");
    store
        .append_events(vec![NewEvent::new(
            event_id.clone(),
            Category::UserIntent,
            identity,
            json!({
                "submissionId": format!("submission:{name}"),
                "acceptanceReceiptRef": format!("receipt:{name}"),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": payload_digest(&json!({"text": name})).expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
            }),
        )])
        .expect("append intent");
    event_id
}

fn source_intent(store: &Store, identity: &Identity, name: &str, text: &str) -> String {
    let event_id = format!("event:{name}");
    let blob = store.put_blob(text.as_bytes()).expect("source blob");
    store
        .append_events(vec![NewEvent::new(
            event_id.clone(),
            Category::UserIntent,
            identity,
            json!({
                "submissionId": format!("submission:{name}"),
                "acceptanceReceiptRef": format!("receipt:{name}"),
                "intentKind": "user_message",
                "sourceKind": "ui",
                "payloadDigest": payload_digest(&json!({"text": text})).expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": blob,
                "userTextRef": blob,
                "userTextVersion": 1,
                "workspaceId": WORKSPACE,
                "personaId": PERSONA,
            }),
        )])
        .expect("append source intent");
    event_id
}

fn lane(store: &Store, identity: &Identity, name: &str) -> String {
    let event_id = format!("event:{name}");
    store
        .append_events(vec![NewEvent::new(
            event_id.clone(),
            Category::Branch,
            identity,
            json!({
                "kind": "background_started",
                "taskId": format!("task:{name}"),
                "revision": 1,
                "program": "probe",
            }),
        )])
        .expect("append lane record");
    event_id
}

/// A lineage of `forks` forks: the root publishes two messages and is forked at the
/// second (`cut = 1`); every later branch publishes one message and is forked in front
/// of it (`cut = 0`, legal because that branch is itself a fork). Returns the branch
/// ids root-first.
fn fork_chain(store: &Store, session: &str, forks: usize) -> Vec<String> {
    let root = identity(session, "branch:0");
    intent(store, &root, "root-1");
    let mut anchor = intent(store, &root, "root-2");
    store
        .publish_through(session, "branch:0", 2)
        .expect("publish the root");

    let mut branches = vec!["branch:0".to_string()];
    let mut parent = root;
    for index in 1..=forks {
        let branch = format!("branch:{index}");
        let fork = store
            .record_branch_fork(BranchForkRequest::recall(
                &parent,
                format!("event:fork-{index}"),
                branch.clone(),
                "turn:fork",
                anchor.as_str(),
            ))
            .expect("fork declaration");
        assert_eq!(
            fork.forked_at_sequence,
            if index == 1 { 1 } else { 0 },
            "the root cut sits in front of its second message, every later cut in front \
             of the branch's only message"
        );
        let child = identity(session, &branch);
        anchor = intent(store, &child, &format!("child-{index}"));
        store
            .publish_through(session, &branch, 1)
            .expect("publish the child");
        parent = child;
        branches.push(branch);
    }
    branches
}

fn read_lineage_depth(forks: usize) -> Result<Vec<String>, StoreError> {
    let root = temp_root(&format!("depth-{forks}"));
    let store = open(&root);
    let session = "session:lineage";
    let branches = fork_chain(&store, session, forks);
    let leaf = branches.last().expect("the leaf").clone();
    let history = store.canonical_history(session, &leaf, 0);
    let outcome = history.map(|history| {
        history
            .events
            .iter()
            .map(|event| event.event_id.clone())
            .collect::<Vec<_>>()
    });
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
    outcome
}

#[test]
fn a_lineage_one_fork_below_the_cap_reads() {
    let events = read_lineage_depth(MAX_LINEAGE_DEPTH - 1).expect("63 forks are legal");
    assert_eq!(events, ["event:root-1", "event:child-63"]);
}

#[test]
fn a_lineage_at_the_cap_reads() {
    let events = read_lineage_depth(MAX_LINEAGE_DEPTH).expect("64 forks are legal");
    assert_eq!(events, ["event:root-1", "event:child-64"]);
}

#[test]
fn a_lineage_one_fork_past_the_cap_is_refused() {
    let error =
        read_lineage_depth(MAX_LINEAGE_DEPTH + 1).expect_err("65 forks exceed the walker's bound");
    match error {
        StoreError::BranchUnrecoverable { reason, .. } => {
            assert_eq!(reason, "lineage_too_deep");
        }
        other => panic!("expected lineage_too_deep, got {other:?}"),
    }
}

#[test]
fn a_head_can_fork_against_a_visible_ancestor_anchor_at_a_lineage_cut() {
    let root = temp_root("ancestor-anchor");
    let store = open(&root);
    let session = "session:ancestor-anchor";
    let a = identity(session, "branch:a");
    let _first = intent(&store, &a, "a-first");
    let second = intent(&store, &a, "a-second");
    let third = intent(&store, &a, "a-third");
    store
        .append_events(vec![
            NewEvent::new(
                "event:a-late-model",
                Category::ModelMessage,
                &a,
                json!({
                    "requestId": "request:a-late",
                    "providerId": "provider:test",
                    "modelId": "model:test",
                    "blocks": [{"kind": "text", "text": "old answer"}],
                }),
            ),
            NewEvent::new(
                "event:a-late-tool",
                Category::ToolCall,
                &a,
                json!({
                    "operationId": "operation:a-late",
                    "toolName": "fs.read",
                    "toolImplementationVersion": "1",
                    "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                    "effectClass": "read",
                    "target": {"targetKind": "file", "normalizedTarget": "notes.md"},
                }),
            ),
        ])
        .expect("append old model and tool records");
    store
        .publish_through(session, "branch:a", 5)
        .expect("publish a");

    store
        .record_branch_fork(BranchForkRequest::recall(
            &a,
            "event:fork-a-b",
            "branch:b",
            "turn:a",
            third.as_str(),
        ))
        .expect("first fork");
    let b = identity(session, "branch:b");
    let b_local = intent(&store, &b, "b-local");
    store
        .publish_through(session, "branch:b", 1)
        .expect("publish b");

    let ancestor_fork = store
        .record_branch_fork(BranchForkRequest::recall(
            &b,
            "event:fork-b-c",
            "branch:c",
            "turn:a",
            second.as_str(),
        ))
        .expect("a visible ancestor is a valid recall anchor");
    assert_eq!(ancestor_fork.parent_branch_id, "branch:b");
    assert_eq!(ancestor_fork.forked_at_sequence, 0);
    assert_eq!(ancestor_fork.anchor_event_id, second);
    assert_eq!(ancestor_fork.anchor_branch_id.as_deref(), Some("branch:a"));
    assert_eq!(ancestor_fork.anchor_lineage_position, Some(2));
    assert_eq!(ancestor_fork.lineage_cut, Some(1));

    let root = root.clone();
    drop(store);
    let reopened = open(&root);
    let c = identity(session, "branch:c");
    intent(&reopened, &c, "c-new-input");
    reopened
        .publish_through(session, "branch:c", 1)
        .expect("publish c input");
    let competing_same_cut = reopened
        .record_branch_fork(BranchForkRequest::recall(
            &b,
            "event:fork-b-other",
            "branch:c-other",
            "turn:a",
            second.as_str(),
        ))
        .expect_err("a second head for one lineage cut is refused");
    assert!(matches!(
        competing_same_cut,
        StoreError::BranchUnrecoverable {
            reason: "competing_head",
            ..
        }
    ));
    let history = reopened
        .canonical_history(session, "branch:c", 0)
        .expect("canonical history after restart");
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| (event.event_id.as_str(), event.sequence))
            .collect::<Vec<_>>(),
        [("event:a-first", 1), ("event:c-new-input", 2)]
    );
    assert!(
        !history.events.iter().any(|event| event.event_id == b_local),
        "the intermediate branch's local records are after the ancestor cut"
    );
    for old_event in ["event:a-third", "event:a-late-model", "event:a-late-tool"] {
        assert!(
            !history.events.iter().any(|event| event.event_id == old_event),
            "the recalled message and its later model/tool records stay behind the cut: {old_event}"
        );
    }
    let c = identity(session, "branch:c");
    let next = reopened
        .record_branch_fork(BranchForkRequest::recall(
            &c,
            "event:fork-c-d",
            "branch:d",
            "turn:a",
            "event:a-first",
        ))
        .expect("the inherited first anchor supports a zero cut");
    assert_eq!(next.forked_at_sequence, 0);
    assert_eq!(next.lineage_cut, Some(0));
    let d = identity(session, "branch:d");
    intent(&reopened, &d, "d-new-input");
    reopened
        .publish_through(session, "branch:d", 1)
        .expect("publish d input");
    let d_history = reopened
        .canonical_history(session, "branch:d", 0)
        .expect("the second ancestor cut composes");
    assert_eq!(
        d_history
            .events
            .iter()
            .map(|event| (event.event_id.as_str(), event.sequence))
            .collect::<Vec<_>>(),
        [("event:d-new-input", 1)]
    );

    drop(reopened);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_middle_ancestor_anchor_cuts_every_later_segment_and_keeps_the_earlier_one() {
    let root = temp_root("middle-ancestor");
    let store = open(&root);
    let session = "session:middle-ancestor";
    let a = identity(session, "branch:a");
    let a1 = intent(&store, &a, "a1");
    let a2 = intent(&store, &a, "a2");
    store
        .publish_through(session, "branch:a", 2)
        .expect("publish a");

    store
        .record_branch_fork(BranchForkRequest::recall(
            &a,
            "event:fork-a-b",
            "branch:b",
            "turn:a",
            &a2,
        ))
        .expect("a forks b");
    let b = identity(session, "branch:b");
    let b1 = intent(&store, &b, "b1");
    let b2 = intent(&store, &b, "b2");
    store
        .publish_through(session, "branch:b", 2)
        .expect("publish b");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &b,
            "event:fork-b-c",
            "branch:c",
            "turn:b",
            &b2,
        ))
        .expect("b forks c");
    let c = identity(session, "branch:c");
    let c1 = intent(&store, &c, "c1");
    store
        .publish_through(session, "branch:c", 1)
        .expect("publish c");
    let a_before = store
        .read_all_events(session, "branch:a")
        .expect("a events");
    let b_before = store
        .read_all_events(session, "branch:b")
        .expect("b events");

    let fork = store
        .record_branch_fork(BranchForkRequest::recall(
            &c,
            "event:fork-c-d",
            "branch:d",
            "turn:b",
            &b1,
        ))
        .expect("a middle ancestor anchor is a valid cut");
    assert_eq!(fork.parent_branch_id, "branch:c");
    assert_eq!(fork.forked_at_sequence, 0);
    assert_eq!(fork.anchor_branch_id.as_deref(), Some("branch:b"));
    assert_eq!(fork.anchor_lineage_position, Some(2));
    assert_eq!(fork.lineage_cut, Some(1));

    let repeated = store
        .record_branch_fork(BranchForkRequest::recall(
            &c,
            "event:fork-c-d-again",
            "branch:d",
            "turn:b",
            &b1,
        ))
        .expect("the same inherited recall is idempotent");
    assert_eq!(repeated, fork);
    let competing = store
        .record_branch_fork(BranchForkRequest::recall(
            &c,
            "event:fork-c-e",
            "branch:e",
            "turn:b",
            &b1,
        ))
        .expect_err("one inherited cut has one new head");
    match competing {
        StoreError::BranchUnrecoverable { reason, .. } => assert_eq!(reason, "competing_head"),
        other => panic!("expected competing_head, got {other:?}"),
    }

    let d = identity(session, "branch:d");
    let d1 = intent(&store, &d, "d1");
    store
        .publish_through(session, "branch:d", 1)
        .expect("publish d");
    let history = store
        .canonical_history(session, "branch:d", 0)
        .expect("canonical history");
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        vec![(a1.clone(), 1), (d1.clone(), 2)],
        "the earlier ancestor prefix stays, the middle branch and its descendants are cut"
    );
    for absent in [&a2, &b1, &b2, &c1] {
        assert!(
            !history.events.iter().any(|event| &event.event_id == absent),
            "{absent} must not enter the new head"
        );
    }
    assert_eq!(
        store
            .read_all_events(session, "branch:a")
            .expect("a unchanged"),
        a_before,
        "the fork is not written back into the first ancestor"
    );
    assert_eq!(
        store
            .read_all_events(session, "branch:b")
            .expect("b unchanged"),
        b_before,
        "the fork is not written back into the middle ancestor"
    );

    drop(store);
    let reopened = open(&root);
    let history = reopened
        .canonical_history(session, "branch:d", 0)
        .expect("canonical history after reopen");
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        vec![(a1, 1), (d1, 2)]
    );
    drop(reopened);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn clear_and_delete_accept_an_empty_child_of_an_inherited_anchor_fork() {
    for mode in ["clear", "delete"] {
        let root = temp_root(&format!("inherited-{mode}"));
        let store = open(&root);
        let session = "session:inherited-clear";
        let a = identity(session, "branch:a");
        intent(&store, &a, "a1");
        let a2 = intent(&store, &a, "a2");
        let a3 = intent(&store, &a, "a3");
        store
            .publish_through(session, "branch:a", 3)
            .expect("publish a");
        store
            .record_branch_fork(BranchForkRequest::recall(
                &a,
                "event:fork-a-b",
                "branch:b",
                "turn:a",
                &a3,
            ))
            .expect("a forks b");
        let b = identity(session, "branch:b");
        store
            .record_branch_fork(BranchForkRequest::recall(
                &b,
                "event:fork-b-c",
                "branch:c",
                "turn:a",
                &a2,
            ))
            .expect("b forks c at an inherited anchor");
        let c = identity(session, "branch:c");
        let cleared = store
            .invalidate_history_memory(&c, mode)
            .unwrap_or_else(|error| panic!("{mode} on an empty inherited head: {error}"));
        assert_eq!(cleared["invalidated"], json!(true));
        let history = store
            .canonical_history(session, "branch:c", 0)
            .expect("canonical history after clear");
        assert!(
            history.events.is_empty(),
            "{mode} hides every inherited record: {:?}",
            history.events
        );
        let visibility = store
            .branch_visibility(session, "branch:c")
            .expect("visibility");
        assert!(visibility.boundary_row > 0);
        assert_eq!(visibility.boundary_deleted, mode == "delete");
        drop(store);
        let _ = std::fs::remove_dir_all(&root);
    }
}

#[test]
fn history_sources_see_only_the_inherited_prefix_and_report_canonical_positions() {
    let root = temp_root("inherited-sources");
    let store = open(&root);
    let session = "session:inherited-sources";
    let a = identity(session, "branch:a");
    let a1 = source_intent(&store, &a, "a1", "A1 prefix");
    let a2 = source_intent(&store, &a, "a2", "A2 target");
    let a3 = source_intent(&store, &a, "a3", "A3 after target");
    let a4 = source_intent(&store, &a, "a4", "A4 fork anchor");
    store
        .publish_through(session, "branch:a", 4)
        .expect("publish a");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &a,
            "event:fork-a-b",
            "branch:b",
            "turn:a",
            &a4,
        ))
        .expect("a forks b");
    let b = identity(session, "branch:b");
    let b1 = source_intent(&store, &b, "b1", "B1 middle branch");
    store
        .publish_through(session, "branch:b", 1)
        .expect("publish b");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &b,
            "event:fork-b-c",
            "branch:c",
            "turn:a",
            &a2,
        ))
        .expect("b forks c at an inherited anchor");
    let c = identity(session, "branch:c");
    let c1 = source_intent(&store, &c, "c1", "C1 new input");
    store
        .publish_through(session, "branch:c", 1)
        .expect("publish c");

    for hidden in [&a2, &a3, &a4, &b1] {
        let reply = store
            .history_memory_source(&c, WORKSPACE, PERSONA, hidden, None)
            .expect("history source read");
        assert!(
            reply["sources"]
                .as_array()
                .is_some_and(|sources| sources.is_empty()),
            "a record at or after the inherited cut must not be signed: {hidden}: {reply}"
        );
    }
    for (visible, source_branch, position) in [(&a1, "branch:a", 1u64), (&c1, "branch:c", 2u64)] {
        let reply = store
            .history_memory_source(&c, WORKSPACE, PERSONA, visible, None)
            .expect("visible history source");
        let source = reply["sources"]
            .as_array()
            .and_then(|sources| sources.first())
            .unwrap_or_else(|| panic!("{visible} must be signed: {reply}"));
        assert_eq!(source["eventId"], json!(visible));
        assert_eq!(source["sourceBranch"], json!(source_branch));
        assert_eq!(
            source["sequence"],
            json!(position),
            "{visible} is reported at its lineage position"
        );
    }
    let page = store
        .history_memory_sources(
            &c,
            WORKSPACE,
            PERSONA,
            Some(HistoryPage {
                before: None,
                limit: None,
            }),
        )
        .expect("paged history sources");
    let mut seen: Vec<(String, u64)> = page["sources"]
        .as_array()
        .expect("sources")
        .iter()
        .map(|source| {
            (
                source["eventId"].as_str().expect("event id").to_string(),
                source["sequence"].as_u64().expect("sequence"),
            )
        })
        .collect();
    seen.sort();
    assert_eq!(
        seen,
        vec![(a1, 1), (c1, 2)],
        "the paged reader exposes the same visible prefix and positions"
    );

    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_branch_lane_projection_resolves_the_fork_cut() {
    let root = temp_root("lane-cut");
    let store = open(&root);
    let session = "session:lane";
    let parent = identity(session, "branch:parent");

    let inherited_lane = lane(&store, &parent, "parent-lane-below-cut");
    let anchor = intent(&store, &parent, "parent-anchor");
    let above_cut_lane = lane(&store, &parent, "parent-lane-above-cut");
    store
        .publish_through(session, "branch:parent", 3)
        .expect("publish the parent");

    store
        .record_branch_fork(BranchForkRequest::recall(
            &parent,
            "event:fork",
            "branch:child",
            "turn:fork",
            anchor.as_str(),
        ))
        .expect("fork declaration");
    let child = identity(session, "branch:child");
    let own_lane = lane(&store, &child, "child-lane");
    store
        .publish_through(session, "branch:child", 1)
        .expect("publish the child");

    let kinds = ["background_started"];
    let events = store
        .branch_lane_events_in_lineage(session, "branch:child", &kinds)
        .expect("lane read");
    assert_eq!(
        events
            .iter()
            .map(|event| event.event_id.as_str())
            .collect::<Vec<_>>(),
        [inherited_lane.as_str(), own_lane.as_str()],
        "the parent's lane record in front of the cut is inherited, the one behind it \
         is not, and the child's own record follows"
    );
    assert_eq!(events[0].identity.branch_id, "branch:parent");
    assert_eq!(events[1].identity.branch_id, "branch:child");
    assert!(
        !events.iter().any(|event| event.event_id == above_cut_lane),
        "a parent lane record above the cut belongs to the parent's superseded head"
    );

    // The same cut, stated by the history reader, in lineage positions.
    let history = store
        .canonical_history(session, "branch:child", 0)
        .expect("canonical history");
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| (event.sequence, event.event_id.as_str()))
            .collect::<Vec<_>>(),
        [(1, inherited_lane.as_str()), (2, own_lane.as_str())]
    );

    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
