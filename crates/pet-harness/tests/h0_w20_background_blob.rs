#![cfg(windows)]
use pet_kernel::{
    ports::{Tool, ToolContext},
    CancelToken, Identity,
};
use pet_store::{ReferencedBlob, Store, StoreOptions};
use pet_tools::background::{BackgroundProcesses, ExecList, ExecStart, BACKGROUND_CAPTURE_BYTES};
use serde_json::json;
use std::{
    sync::Arc,
    time::{Duration, Instant},
};

#[test]
fn background_output_past_the_preview_is_a_readable_scoped_blob() {
    check_output(b"all bytes including the tail\n".repeat(BACKGROUND_CAPTURE_BYTES / 10));
}

#[test]
fn empty_output_is_a_real_empty_blob() {
    check_output(Vec::new());
}

#[test]
fn non_utf8_output_is_preserved() {
    check_output(vec![0xff, 0x80, 0x41]);
}

fn check_output(expected: Vec<u8>) {
    let root = std::env::temp_dir().join(format!(
        "w20-blob-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        expected.len()
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    std::fs::write(root.join("workspace/output.txt"), &expected).unwrap();
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:w20",
        "instance:w20",
        1,
    ))
    .unwrap();
    let processes = Arc::new(BackgroundProcesses::new());
    processes.set_output_blob(Arc::new(pet_harness::output_blob::StoreOutputBlob(
        store.clone(),
    )));
    let ctx = ToolContext {
        identity: Identity::new(
            "profile:w20",
            "instance:w20",
            1,
            "backend:w20",
            "session:w20",
            "branch:w20",
        )
        .with_turn("turn:w20")
        .with_operation("operation:w20"),
        workspace_root: root.join("workspace"),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let start = ExecStart::new(processes.clone());
    let prepared = start
        .prepare(
            &json!({"program":"cmd", "args":["/c", "type", "output.txt"]}),
            &ctx,
        )
        .unwrap();
    let rt = tokio::runtime::Runtime::new().unwrap();
    let execution = rt.block_on(start.execute(&prepared, ctx.clone(), CancelToken::new()));
    assert_eq!(
        execution.outcome,
        pet_kernel::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let list = ExecList::new(processes);
    let prepared = list.prepare(&json!({}), &ctx).unwrap();
    let deadline = Instant::now() + Duration::from_secs(15);
    let row = loop {
        let execution = rt.block_on(list.execute(&prepared, ctx.clone(), CancelToken::new()));
        let row = execution.details.unwrap()["processes"][0].clone();
        if row["state"] != "running" && row["stdout"]["complete"] == true {
            break row;
        }
        assert!(Instant::now() < deadline, "output never completed: {row}");
        std::thread::yield_now();
    };
    let digest = row["stdout"]["blobRef"]["digest"]
        .as_str()
        .expect("full output blob");
    match store.read_referenced_blob("profile:w20", digest).unwrap() {
        ReferencedBlob::Bytes(bytes) => assert_eq!(bytes, expected),
        other => panic!("reference must be readable: {other:?}"),
    }
    assert!(store.read_referenced_blob("profile:other", digest).is_err());
    assert_eq!(
        row["stdout"]["omittedBytes"].as_u64().unwrap(),
        expected.len().saturating_sub(BACKGROUND_CAPTURE_BYTES) as u64
    );
    drop(list);
    drop(start);
    drop(store);
    drop(rt);
    std::fs::remove_dir_all(root).unwrap();
}
