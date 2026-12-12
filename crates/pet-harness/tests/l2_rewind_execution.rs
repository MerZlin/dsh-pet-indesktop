use pet_harness::rewind_service::RewindService;
use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{RewindPort, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity, Outcome};
use pet_store::{Store, StoreOptions};
use pet_tools::FsWrite;

#[test]
fn restore_uses_first_pre_and_last_tool_post_and_keeps_external_changes() {
    let root = std::env::temp_dir().join(format!(
        "l2-restore-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let path = root.join("note.txt");
    std::fs::write(&path, "A").unwrap();
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let service = RewindService(store);
    let mut identity = Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:default",
        "session:test",
        "branch:main",
    );
    identity.turn_id = Some("turn:first".into());
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let mut ctx = ToolContext {
        identity: identity.clone(),
        workspace_root: root.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let target = json!({"path": pet_kernel::paths::display_path(&path)});
    for (operation, content) in [("operation:first", "B"), ("operation:last", "C")] {
        ctx.identity.operation_id = Some(operation.into());
        let mut arguments = target.clone();
        arguments["content"] = json!(content);
        let call = FsWrite.prepare(&arguments, &ctx).unwrap();
        let pre = service
            .prepare(&ctx.identity, &FsWrite.rewind_targets(&call, &ctx).unwrap())
            .unwrap();
        let result = runtime.block_on(FsWrite.execute(&call, ctx.clone(), CancelToken::new()));
        assert_eq!(result.outcome, Outcome::Succeeded);
        service.settle(&ctx.identity, pre, &result).unwrap();
    }
    let tool = service.restore_tool(&identity, "turn:first", None).unwrap();
    ctx.identity.operation_id = Some("operation:restore".into());
    let call = tool.prepare(&target, &ctx).unwrap();
    std::fs::write(&path, "external D").unwrap();
    let result = runtime.block_on(tool.execute(&call, ctx.clone(), CancelToken::new()));
    assert_ne!(result.outcome, Outcome::Succeeded);
    assert_eq!(std::fs::read(&path).unwrap(), b"external D");
    std::fs::write(&path, "C").unwrap();
    for expected_write in [true, false] {
        let call = tool.prepare(&target, &ctx).unwrap();
        let result = runtime.block_on(tool.execute(&call, ctx.clone(), CancelToken::new()));
        assert_eq!(result.outcome, Outcome::Succeeded, "{}", result.summary);
        assert_eq!(result.side_effect_started, expected_write);
        assert_eq!(std::fs::read(&path).unwrap(), b"A");
    }
    drop(service);
    std::fs::remove_dir_all(root).unwrap();
}
use serde_json::json;

#[test]
fn later_committed_write_does_not_make_an_unknown_earlier_effect_reversible() {
    let root = std::env::temp_dir().join(format!(
        "l2-unknown-chain-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let store = Store::open(StoreOptions::new(
        root.clone(),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let mut identity = Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:default",
        "session:test",
        "branch:main",
    );
    identity.turn_id = Some("turn:first".into());
    for (id, entry) in [
        (
            "operation:unknown",
            json!({"target":{"normalized":"note.txt"}, "before":null, "status":"unverified"}),
        ),
        (
            "operation:write",
            json!({"target":{"normalized":"note.txt"}, "before":null, "after":{"state":"file", "digest":sha256_digest(b"B")}}),
        ),
    ] {
        identity.operation_id = Some(id.into());
        store
            .rewind_prepare(
                identity.clone(),
                json!({"status":"settled", "entries":[entry]}),
                vec![],
            )
            .unwrap();
    }
    let service = RewindService(store);
    let rows = service.entries(&identity, "turn:first").unwrap();
    assert_eq!(rows[0]["status"], "unverified");
    assert!(rows[0].get("after").is_none());
    assert!(service
        .restore_tool(&identity, "turn:first", None)
        .unwrap()
        .0
        .is_empty());
    drop(service);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn execution_pre_is_original_and_post_never_adopts_external_bytes() {
    let root = std::env::temp_dir().join(format!(
        "l2-rewind-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let target = workspace.join("note.txt");
    std::fs::write(&target, b"original A").unwrap();
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let mut identity = Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:default",
        "session:test",
        "branch:main",
    );
    identity.turn_id = Some("turn:first".into());
    identity.operation_id = Some("operation:write".into());
    let ctx = ToolContext {
        identity: identity.clone(),
        workspace_root: workspace.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let tool = FsWrite;
    let prepared = tool
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(&target), "content": "tool B"}),
            &ctx,
        )
        .unwrap();
    let service = RewindService(store.clone());
    let before = service
        .prepare(&identity, &tool.rewind_targets(&prepared, &ctx).unwrap())
        .unwrap();
    let durable = service.read(&identity, "turn:first").unwrap();
    assert_eq!(durable[0]["status"], "prepared");
    assert_eq!(
        durable[0]["entries"][0]["before"]["digest"],
        sha256_digest(b"original A")
    );
    let execution = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(tool.execute(&prepared, ctx, CancelToken::new()));
    assert_eq!(execution.outcome, Outcome::Succeeded);
    std::fs::write(&target, b"external C").unwrap();
    service.settle(&identity, before, &execution).unwrap();
    let rows = service.read(&identity, "turn:first").unwrap();
    assert_eq!(
        rows[0]["entries"][0]["after"]["digest"],
        sha256_digest(b"tool B")
    );
    assert_eq!(std::fs::read(&target).unwrap(), b"external C");
    assert!(store
        .blob_is_referenced("profile:test", &sha256_digest(b"original A"))
        .unwrap());
    let mut other = identity.clone();
    other.session_id = "session:other".into();
    assert!(service.read(&other, "turn:first").unwrap().is_empty());
    drop(service);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn snapshot_refuses_changed_target_without_writing_tool_bytes() {
    let root = std::env::temp_dir().join(format!(
        "l2-stale-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let target = root.join("note.txt");
    std::fs::write(&target, b"A").unwrap();
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let mut identity = Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:default",
        "session:test",
        "branch:main",
    );
    identity.turn_id = Some("turn:first".into());
    identity.operation_id = Some("operation:write".into());
    let ctx = ToolContext {
        identity: identity.clone(),
        workspace_root: root.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let prepared = FsWrite
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(&target), "content": "B"}),
            &ctx,
        )
        .unwrap();
    std::fs::write(&target, b"external C").unwrap();
    let service = RewindService(store.clone());
    assert!(service
        .prepare(&identity, &FsWrite.rewind_targets(&prepared, &ctx).unwrap())
        .is_err());
    assert!(service.read(&identity, "turn:first").unwrap().is_empty());
    assert_eq!(std::fs::read(&target).unwrap(), b"external C");
    drop(service);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn new_file_pre_is_absent_and_unknown_execution_has_no_invented_after() {
    let root = std::env::temp_dir().join(format!(
        "l2-absent-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let target = root.join("new.txt");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let mut identity = Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:default",
        "session:test",
        "branch:main",
    );
    identity.turn_id = Some("turn:first".into());
    identity.operation_id = Some("operation:write".into());
    let ctx = ToolContext {
        identity: identity.clone(),
        workspace_root: root.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let prepared = FsWrite
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(&target), "content": "B"}),
            &ctx,
        )
        .unwrap();
    let service = RewindService(store.clone());
    let document = service
        .prepare(&identity, &FsWrite.rewind_targets(&prepared, &ctx).unwrap())
        .unwrap();
    assert!(document["entries"][0]["before"].is_null());
    assert!(!target.exists());
    let mut unknown = pet_kernel::ports::ToolExecution::not_started(
        pet_kernel::ErrorClass::ExternalError,
        "lost result",
    );
    unknown.outcome = Outcome::OutcomeUnknown;
    unknown.side_effect_started = true;
    std::fs::write(&target, b"external C").unwrap();
    service.settle(&identity, document, &unknown).unwrap();
    let rows = service.read(&identity, "turn:first").unwrap();
    assert!(rows[0]["entries"][0].get("after").is_none());
    assert_eq!(rows[0]["entries"][0]["status"], "unverified");
    drop(service);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}
