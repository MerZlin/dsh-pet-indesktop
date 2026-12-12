use pet_store::{Store, StoreOptions};
use serde_json::json;

#[test]
fn goals_have_their_own_durable_cas_domain() {
    let root = std::env::temp_dir().join(format!(
        "w18-goals-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let store = Store::open(StoreOptions::new(
        &root,
        "profile:test",
        "instance:first",
        1,
    ))
    .unwrap();
    assert!(store
        .goal_save("goal:one", None, "mutation:first", json!({"revision":1}))
        .unwrap());
    assert!(store
        .goal_save("goal:one", None, "mutation:first", json!({"revision":1}))
        .unwrap());
    assert!(store
        .goal_save("goal:one", Some(1), "mutation:first", json!({"revision":1}))
        .is_err());
    assert!(!store
        .goal_save("goal:one", Some(0), "mutation:stale", json!({"revision":2}))
        .unwrap());
    assert!(store.config_namespaces().unwrap().is_empty());
    assert_eq!(store.goal_read("goal:one").unwrap().unwrap().revision, 1);
    drop(store);
    let reopened = Store::open(StoreOptions::new(
        &root,
        "profile:test",
        "instance:second",
        2,
    ))
    .unwrap();
    assert_eq!(
        reopened.goal_read("goal:one").unwrap().unwrap().document,
        json!({"revision":1})
    );
    assert_eq!(reopened.goal_events("goal:one").unwrap().len(), 1);
    drop(reopened);
    std::fs::remove_dir_all(root).unwrap();
}
