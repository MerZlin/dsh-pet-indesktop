use pet_kernel::{Category, Identity};
use pet_store::{NewEvent, Store, StoreOptions};
use serde_json::json;
use std::path::PathBuf;

#[test]
fn seed_history_memory_benchmark() {
    let Ok(path) = std::env::var("C4_PERF_FIXTURE") else {
        return;
    };
    let root = PathBuf::from(path);
    for count in [10, 100, 500, 1000, 5000] {
        let path = root.join(count.to_string());
        std::fs::create_dir_all(&path).unwrap();
        let store = Store::open(StoreOptions::new(
            &path,
            "profile:local",
            "instance:perf-fixture",
            1,
        ))
        .unwrap();
        let mut batch = Vec::new();
        for index in 0..count {
            let identity = Identity::new(
                "profile:local",
                "instance:perf-fixture",
                1,
                "backend:local-harness",
                "session:c4-benchmark",
                "branch:main",
            )
            .with_turn(&format!("turn:fixture-{index}"));
            let user = match (count, index) {
                (10, 0) => "MONTH_RARE_FERN_613".to_string(),
                (10, 1) => "WEEK_RARE_BRASS_704".to_string(),
                _ => format!("{index}：同机真实内容寻址样本{}", "四季🙂".repeat(8)),
            };
            let age_days = match (count, index) {
                (10, 0) => 34,
                (10, 1) => 9,
                _ => 0,
            };
            let blob = store.put_blob(user.as_bytes()).unwrap();
            let mut event = NewEvent::new(
                format!("event:fixture-{index}"),
                Category::UserIntent,
                &identity,
                json!({"submissionId":format!("submission:fixture-{index}"),
                    "acceptanceReceiptRef":format!("receipt:fixture-{index}"),
                    "intentKind":"user_message", "sourceKind":"ui",
                    "payloadDigest":pet_kernel::canonical::payload_digest(&json!({"text":user})).unwrap(),
                    "canonicalizationVersion":"g1-cjson-v1", "contentRef":blob,
                    "userTextRef":blob, "userTextVersion":1, "workspaceId":"workspace:c4",
                    "personaId":"assistant"}),
            );
            event.recorded_at = pet_kernel::time::format_rfc3339_millis(
                pet_kernel::time::now_epoch_millis().saturating_sub(age_days * 86_400_000),
            );
            batch.push(event);
        }
        let events = store.append_events(batch).unwrap();
        store
            .publish_through(
                "session:c4-benchmark",
                "branch:main",
                events.last().unwrap().sequence,
            )
            .unwrap();
        assert_eq!(
            store
                .high_watermark("session:c4-benchmark", "branch:main")
                .unwrap(),
            count
        );
        println!(
            "{count} real published original intents under {}",
            path.display()
        );
    }
}
