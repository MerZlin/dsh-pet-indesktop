use pet_harness::rewind_service::RewindService;
use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{RewindPort, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity, Outcome};
use pet_store::{Store, StoreOptions};
use serde_json::json;

#[test]
fn restore_original_across_two_commits_and_preserve_external_edit() {
    let root = std::env::temp_dir().join(format!(
        "l2-restore-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let file = root.join("note.txt");
    std::fs::write(&file, b"A").unwrap();
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let service = RewindService(store.clone());
    let mut identity = Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:default",
        "session:test",
        "branch:main",
    );
    identity.turn_id = Some("turn:source".into());
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    for (operation, content) in [("operation:first", "B"), ("operation:second", "D")] {
        identity.operation_id = Some(operation.into());
        let ctx = ToolContext {
            identity: identity.clone(),
            workspace_root: root.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        let call = pet_tools::FsWrite
            .prepare(
                &json!({"path": pet_kernel::paths::display_path(&file), "content": content}),
                &ctx,
            )
            .unwrap();
        let pre = service
            .prepare(
                &identity,
                &pet_tools::FsWrite.rewind_targets(&call, &ctx).unwrap(),
            )
            .unwrap();
        let result = runtime.block_on(pet_tools::FsWrite.execute(&call, ctx, CancelToken::new()));
        service.settle(&identity, pre, &result).unwrap();
    }
    let entries = service.entries(&identity, "turn:source").unwrap();
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["before"]["digest"], sha256_digest(b"A"));
    assert_eq!(entries[0]["after"]["digest"], sha256_digest(b"D"));
    let restore = service
        .restore_tool(&identity, "turn:source", None)
        .unwrap();
    let mut restore_identity = identity.clone();
    restore_identity.turn_id = Some("turn:restore".into());
    restore_identity.operation_id = Some("operation:restore".into());
    let ctx = ToolContext {
        identity: restore_identity,
        workspace_root: root.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let call = restore
        .prepare(
            &json!({"path":pet_kernel::paths::display_path(&file)}),
            &ctx,
        )
        .unwrap();
    std::fs::write(&file, b"external C").unwrap();
    assert!(!restore.recheck(&call, &ctx).unwrap().matched);
    let refused = runtime.block_on(restore.execute(&call, ctx.clone(), CancelToken::new()));
    assert_eq!(refused.outcome, Outcome::NotStarted);
    assert_eq!(std::fs::read(&file).unwrap(), b"external C");
    std::fs::write(&file, b"D").unwrap();
    let call = restore
        .prepare(
            &json!({"path":pet_kernel::paths::display_path(&file)}),
            &ctx,
        )
        .unwrap();
    let result = runtime.block_on(restore.execute(&call, ctx.clone(), CancelToken::new()));
    assert_eq!(result.outcome, Outcome::Succeeded, "{}", result.summary);
    assert_eq!(std::fs::read(&file).unwrap(), b"A");
    let call = restore
        .prepare(
            &json!({"path":pet_kernel::paths::display_path(&file)}),
            &ctx,
        )
        .unwrap();
    let result = runtime.block_on(restore.execute(&call, ctx, CancelToken::new()));
    assert_eq!(result.outcome, Outcome::Succeeded);
    assert_eq!(std::fs::read(&file).unwrap(), b"A");
}
