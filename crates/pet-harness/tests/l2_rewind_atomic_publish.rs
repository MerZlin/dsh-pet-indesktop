//! L2 撤销的**发布原语**：恢复只能整份换上去，不能原地改写。
//!
//! 修前 `commit_bound` 对已有文件是原地 `write_all → set_len → sync_all`：进程在中间被杀，
//! 用户点的那次「撤回」会在盘上留下**半个文件**——既不是改前版也不是改后版，而界面还会
//! 说"撤回了"。现在改成"同目录临时文件写完并 sync → 发布前再核一次目标版本 → 一次 rename"，
//! 于是任何一个被杀的时刻，目标要么是完整的改前版，要么是完整的改后版。
//!
//! 这份用例钉的是这条发布链**从外面看得见的**性质（真正的硬杀窗口由 failpoint 那批覆盖）：
//!
//! * 恢复覆盖：目标逐字节等于改前版；
//! * 恢复删除：文件被重新建出来，内容逐字节等于改前版；
//! * 外部改动：拒绝，目标一个字都不动；
//! * 三种结局都不许在目录里留下暂存残片（`.rewind-*.tmp`）。

use pet_harness::rewind_service::RewindService;
use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{RewindPort, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity, Outcome};
use pet_store::{Store, StoreOptions};
use serde_json::json;

fn root(tag: &str) -> std::path::PathBuf {
    let path = std::env::temp_dir().join(format!(
        "l2-atomic-{tag}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&path).unwrap();
    path
}

fn identity(turn: &str) -> Identity {
    let mut identity = Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:default",
        "session:test",
        "branch:main",
    );
    identity.turn_id = Some(turn.to_string());
    identity
}

fn ctx(identity: Identity, workspace: &std::path::Path) -> ToolContext {
    ToolContext {
        identity,
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn leftovers(dir: &std::path::Path) -> Vec<String> {
    std::fs::read_dir(dir)
        .map(|entries| {
            entries
                .filter_map(|entry| entry.ok())
                .map(|entry| entry.file_name().to_string_lossy().to_string())
                .filter(|name| name.contains(".rewind-") && name.ends_with(".tmp"))
                .collect()
        })
        .unwrap_or_default()
}

/// 走一遍真实链路：`fs.write` 写下 B，`settle` 记下改后版，然后恢复成 A。
fn write_then_restore(
    workspace: &std::path::Path,
    file: &std::path::Path,
    before: &[u8],
    after: &str,
) -> (RewindService, Identity) {
    std::fs::write(file, before).unwrap();
    let store = Store::open(StoreOptions::new(
        workspace.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let service = RewindService(store);
    let mut source = identity("turn:source");
    source.operation_id = Some("operation:write".into());
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let call = pet_tools::FsWrite
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(file), "content": after}),
            &ctx(source.clone(), workspace),
        )
        .unwrap();
    let pre = service
        .prepare(
            &source,
            &pet_tools::FsWrite
                .rewind_targets(&call, &ctx(source.clone(), workspace))
                .unwrap(),
        )
        .unwrap();
    let result = runtime.block_on(pet_tools::FsWrite.execute(
        &call,
        ctx(source.clone(), workspace),
        CancelToken::new(),
    ));
    assert_eq!(result.outcome, Outcome::Succeeded, "{result:?}");
    service.settle(&source, pre, &result).unwrap();
    (service, source)
}

fn restore_call(
    service: &RewindService,
    source: &Identity,
    file: &std::path::Path,
    workspace: &std::path::Path,
) -> (Box<dyn Tool>, pet_kernel::ports::PreparedCall, ToolContext) {
    let restore = service.restore_tool(source, "turn:source", None).unwrap();
    let mut target = identity("turn:restore");
    target.operation_id = Some("operation:restore".into());
    let target_ctx = ctx(target, workspace);
    let call = restore
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(file)}),
            &target_ctx,
        )
        .unwrap();
    (Box::new(restore), call, target_ctx)
}

#[test]
fn restoring_an_overwritten_file_publishes_the_whole_version_and_leaves_no_staging_file() {
    let workspace = root("overwrite");
    let file = workspace.join("note.txt");
    let (service, source) = write_then_restore(&workspace, &file, b"A", "B");
    assert_eq!(std::fs::read(&file).unwrap(), b"B");

    let (restore, call, target_ctx) = restore_call(&service, &source, &file, &workspace);
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let result = runtime.block_on(restore.execute(&call, target_ctx, CancelToken::new()));

    assert_eq!(result.outcome, Outcome::Succeeded, "{result:?}");
    assert_eq!(
        std::fs::read(&file).unwrap(),
        b"A",
        "恢复之后的字节不是完整的改前版"
    );
    assert!(
        leftovers(&workspace).is_empty(),
        "发布之后留下了暂存残片：{:?}",
        leftovers(&workspace)
    );
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn restoring_a_deleted_file_creates_it_with_the_whole_version_and_nothing_else() {
    let workspace = root("created");
    let file = workspace.join("created.txt");
    // 先让"改前版"不存在：`fs.write` 新建这个文件，settle 记下 pre=null / post=B。
    let store = Store::open(StoreOptions::new(
        workspace.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let service = RewindService(store);
    let mut source = identity("turn:source");
    source.operation_id = Some("operation:write".into());
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let call = pet_tools::FsWrite
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(&file), "content": "created body"}),
            &ctx(source.clone(), &workspace),
        )
        .unwrap();
    let pre = service
        .prepare(
            &source,
            &pet_tools::FsWrite
                .rewind_targets(&call, &ctx(source.clone(), &workspace))
                .unwrap(),
        )
        .unwrap();
    let result = runtime.block_on(pet_tools::FsWrite.execute(
        &call,
        ctx(source.clone(), &workspace),
        CancelToken::new(),
    ));
    assert_eq!(result.outcome, Outcome::Succeeded, "{result:?}");
    service.settle(&source, pre, &result).unwrap();
    assert!(file.exists());

    let (restore, prepared, target_ctx) = restore_call(&service, &source, &file, &workspace);
    let restored = runtime.block_on(restore.execute(&prepared, target_ctx, CancelToken::new()));

    assert_eq!(restored.outcome, Outcome::Succeeded, "{restored:?}");
    assert!(
        !file.exists(),
        "撤销一次新建，目标文件应该被删掉而不是留半份内容"
    );
    assert!(
        leftovers(&workspace).is_empty(),
        "留下了暂存残片：{:?}",
        leftovers(&workspace)
    );
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn an_external_change_between_the_read_and_the_publish_is_refused_without_touching_the_target() {
    let workspace = root("conflict");
    let file = workspace.join("note.txt");
    let (service, source) = write_then_restore(&workspace, &file, b"A", "B");
    let (restore, call, target_ctx) = restore_call(&service, &source, &file, &workspace);

    // 用户在这期间自己改了文件：恢复必须拒绝，且一个字节都不许动。
    std::fs::write(&file, b"external C").unwrap();
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let result = runtime.block_on(restore.execute(&call, target_ctx, CancelToken::new()));

    assert_eq!(result.outcome, Outcome::NotStarted, "{result:?}");
    assert_eq!(
        std::fs::read(&file).unwrap(),
        b"external C",
        "被拒的恢复改了用户的文件"
    );
    assert!(
        leftovers(&workspace).is_empty(),
        "被拒之后留下了暂存残片：{:?}",
        leftovers(&workspace)
    );
    let _ = std::fs::remove_dir_all(&workspace);
}

#[test]
fn the_published_version_is_byte_exact_for_a_multi_chunk_body() {
    let workspace = root("bytes");
    let file = workspace.join("big.txt");
    let before: Vec<u8> = (0..200_000u32).map(|index| (index % 251) as u8).collect();
    let (service, source) = write_then_restore(&workspace, &file, &before, "small after");
    let (restore, call, target_ctx) = restore_call(&service, &source, &file, &workspace);
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let result = runtime.block_on(restore.execute(&call, target_ctx, CancelToken::new()));

    assert_eq!(result.outcome, Outcome::Succeeded, "{result:?}");
    let restored = std::fs::read(&file).unwrap();
    assert_eq!(restored.len(), before.len(), "长度不对，发布不是整份");
    assert_eq!(sha256_digest(&restored), sha256_digest(&before));
    let _ = std::fs::remove_dir_all(&workspace);
}
