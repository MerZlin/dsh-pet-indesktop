use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_store::{
    schedule_receipt::{Origin, Receipt},
    Store, StoreOptions,
};
use serde_json::{json, Value};

fn origin() -> Value {
    json!({"profileId":"profile:test", "backendId":"backend:test", "workspaceId":"workspace:test",
        "sessionId":"session:test", "branchId":"branch:main", "turnId":"turn:test", "operationId":"operation:test"})
}

fn row(task: &str, phase: &str, planned: &str, recorded: &str) -> Value {
    let origin = origin();
    let key = if phase == "occurrence" {
        sha256_digest(format!("{task}|{}Z", &planned[..19]).as_bytes())[7..23].to_owned()
    } else {
        String::new()
    };
    let event = payload_digest(&json!([
        "schedule-receipt-v1",
        origin,
        "product:test",
        task,
        phase,
        key
    ]))
    .unwrap();
    json!({"sourceEventId":&event[7..],"taskId":task,"phase":phase,"origin":origin,"productId":"product:test",
        "occurrenceKey":key,"plannedAt":planned,"recordedAt":recorded,
        "status":if phase == "occurrence" { "delivered" } else { phase }, "code":""})
}

#[test]
fn real_binding_limit_releases_cancelled_rows_without_refreshing_old_tokens() {
    let dir = std::env::temp_dir().join(format!(
        "pet-schedule-capacity-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let open = || Store::open(StoreOptions::new(&dir, "profile:test", "instance:test", 1)).unwrap();
    let store = open();
    let bind = |store: &Store, index: u32| {
        store
            .bind_schedule_receipt(
                format!("{index:064x}"),
                serde_json::from_value::<Origin>(origin()).unwrap(),
                "2099-01-01T00:00:00.000Z".into(),
            )
            .unwrap()
    };
    let ts = "2027-01-01T00:00:00.000Z";
    let publish = |store: &Store, index: u32, r: Value| {
        store
            .publish_schedule_receipt(
                format!("{index:064x}"),
                serde_json::from_value::<Receipt>(r).unwrap(),
            )
            .unwrap()
    };
    let task = format!("{:032x}", 0);
    let created = row(&task, "created", ts, ts);
    for i in 0..4096 {
        assert!(bind(&store, i));
        assert_eq!(
            publish(&store, i, row(&format!("{i:032x}"), "created", ts, ts)),
            "accepted"
        );
    }
    assert!(!bind(&store, 4096));
    assert_eq!(
        publish(&store, 0, row(&task, "cancelled", ts, ts)),
        "accepted"
    );
    assert!(
        bind(&store, 4096),
        "an explicit cancellation makes one binding reclaimable under pressure"
    );
    drop(store);
    let store = open();
    assert_eq!(publish(&store, 0, created.clone()), "replayed");
    let mut changed = created;
    changed["code"] = json!("other");
    assert_eq!(publish(&store, 0, changed), "conflict");
    assert_eq!(
        publish(&store, 0, row(&task, "occurrence", ts, ts)),
        "refused"
    );
    assert_eq!(
        publish(&store, 4096, row(&task, "created", ts, ts)),
        "conflict"
    );
}

const EARLY: &str = "2027-01-01T00:00:00.000Z";
const LATE: &str = "2027-01-02T00:00:00.000Z";
const TASK: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const OTHER_TASK: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

struct Fixture(std::path::PathBuf);

impl Fixture {
    fn new(name: &str) -> Self {
        Self(std::env::temp_dir().join(format!(
            "pet-schedule-{name}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis(),
        )))
    }

    fn open(&self) -> Store {
        Store::open(StoreOptions::new(
            &self.0,
            "profile:test",
            "instance:test",
            1,
        ))
        .unwrap()
    }

    fn db(&self) -> rusqlite::Connection {
        rusqlite::Connection::open(pet_store::schema::db_path(&self.0)).unwrap()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        std::fs::remove_dir_all(&self.0).unwrap();
    }
}

fn bind(store: &Store, index: u32, one_shot: bool) -> bool {
    store
        .bind_schedule_receipt_with_lifecycle(
            format!("{index:064x}"),
            serde_json::from_value(origin()).unwrap(),
            "2099-01-01T00:00:00.000Z".into(),
            None,
            one_shot,
        )
        .unwrap()
}

fn send(store: &Store, index: u32, receipt: &Value) -> &'static str {
    store
        .publish_schedule_receipt(
            format!("{index:064x}"),
            serde_json::from_value(receipt.clone()).unwrap(),
        )
        .unwrap()
}

fn fill(db: &rusqlite::Connection, phase: &str) {
    db.execute("WITH RECURSIVE ids(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM ids WHERE i <
        (SELECT 16384-count(*) FROM schedule_receipt))
        INSERT INTO schedule_receipt SELECT printf('%064x',i),'seed',printf('%032x',i),
        CASE WHEN ?1='created' THEN '' ELSE printf('%016x',i) END,
        ?1,'profile:test','backend:test','product:test','workspace:test','session:test','branch:main',
        'turn:test','operation:test',?2,?2,'created','' FROM ids", (phase, LATE)).unwrap();
    assert_eq!(count(db, "schedule_receipt"), 16_384);
}

fn count(db: &rusqlite::Connection, table: &str) -> i64 {
    db.query_row(&format!("SELECT count(*) FROM {table}"), [], |row| {
        row.get(0)
    })
    .unwrap()
}

fn state(db: &rusqlite::Connection) -> (i64, i64, i64, i64) {
    let generation = db
        .query_row(
            "SELECT generation FROM schedule_projection_state",
            [],
            |row| row.get(0),
        )
        .unwrap();
    (
        count(db, "schedule_binding"),
        count(db, "schedule_receipt"),
        count(db, "schedule_binding_lifecycle"),
        generation,
    )
}

#[test]
fn lost_cancel_response_reconfirms_after_binding_and_projection_eviction() {
    lost_response("cancelled", false);
}

#[test]
fn lost_one_shot_response_reconfirms_after_binding_and_projection_eviction() {
    lost_response("occurrence", true);
}

fn lost_response(phase: &str, one_shot: bool) {
    let root = Fixture::new(phase);
    let store = root.open();
    assert!(bind(&store, 0, one_shot));
    let created = row(TASK, "created", EARLY, EARLY);
    let terminal = row(TASK, phase, EARLY, EARLY);
    // Commit at H without recording an acknowledgement at the caller.
    assert_eq!(send(&store, 0, &created), "accepted");
    assert_eq!(send(&store, 0, &terminal), "accepted");
    let db = root.db();
    fill(&db, "created");
    store.maintain_schedule_projection().unwrap();
    assert_eq!(count(&db, "schedule_binding"), 0);
    let projection: i64 = db
        .query_row(
            "SELECT count(*) FROM schedule_receipt WHERE task_id=?1",
            [TASK],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(projection, 0);
    drop(store);
    let store = root.open();
    let before = state(&db);
    for receipt in [created, terminal] {
        assert_eq!(send(&store, 0, &receipt), "replayed");
        let mut changed = receipt.clone();
        changed["code"] = json!("different");
        assert_eq!(send(&store, 0, &changed), "conflict");
        assert_eq!(send(&store, 1, &receipt), "refused");
    }
    assert_eq!(
        send(&store, 0, &row(TASK, "occurrence", LATE, LATE)),
        "refused"
    );
    assert_eq!(
        send(&store, 0, &row(OTHER_TASK, "created", LATE, LATE)),
        "refused"
    );
    assert_eq!(state(&db), before);
    assert!(bind(&store, 1, false));
    assert_eq!(
        send(&store, 1, &row(TASK, "created", EARLY, EARLY)),
        "conflict"
    );
}

#[test]
fn full_one_shot_rejects_earlier_second_occurrence_without_sweeping() {
    let root = Fixture::new("one-shot-late-first");
    let store = root.open();
    assert!(bind(&store, 0, true));
    assert_eq!(
        send(&store, 0, &row(TASK, "created", EARLY, EARLY)),
        "accepted"
    );
    let late = row(TASK, "occurrence", LATE, LATE);
    assert_eq!(send(&store, 0, &late), "accepted");
    let db = root.db();
    fill(&db, "created");
    let before = state(&db);
    let early = row(TASK, "occurrence", EARLY, LATE);
    assert_eq!(send(&store, 0, &early), "conflict");
    assert_eq!(state(&db), before);
    drop(store);
    let store = root.open();
    assert_eq!(send(&store, 0, &late), "replayed");
    let mut changed = late;
    changed["code"] = json!("different");
    assert_eq!(send(&store, 0, &changed), "conflict");
    assert_eq!(send(&store, 0, &early), "conflict");
    assert_eq!(state(&db), before);
}

#[test]
fn priority_insert_conflict_rolls_back_binding_sweep_and_floor() {
    let root = Fixture::new("priority-rollback");
    let store = root.open();
    assert!(bind(&store, 0, false));
    assert!(bind(&store, 1, true));
    assert_eq!(
        send(&store, 0, &row(TASK, "created", EARLY, EARLY)),
        "accepted"
    );
    assert_eq!(
        send(&store, 0, &row(TASK, "cancelled", EARLY, EARLY)),
        "accepted"
    );
    assert_eq!(
        send(&store, 1, &row(OTHER_TASK, "created", EARLY, EARLY)),
        "accepted"
    );
    let db = root.db();
    fill(&db, "occurrence");
    // Force a late insert refusal after the normal priority sweep ran.
    db.execute_batch(
        "CREATE TRIGGER refuse_new_occurrence BEFORE INSERT ON schedule_receipt
        WHEN NEW.phase='occurrence' BEGIN SELECT RAISE(IGNORE); END;",
    )
    .unwrap();
    let before = state(&db);
    assert_eq!(
        send(&store, 1, &row(OTHER_TASK, "occurrence", EARLY, LATE)),
        "conflict"
    );
    assert_eq!(state(&db), before);
}

#[test]
fn priority_rechecks_floor_after_cleanup_and_rolls_back() {
    let root = Fixture::new("post-cleanup-floor");
    let store = root.open();
    assert!(bind(&store, 0, true));
    assert_eq!(
        send(&store, 0, &row(TASK, "created", EARLY, EARLY)),
        "accepted"
    );
    let db = root.db();
    fill(&db, "occurrence");
    // Model a floor advance inside the sweep without giving the incoming task a
    // prior terminal occurrence (which would short-circuit the priority path).
    db.execute_batch(
        "CREATE TRIGGER advance_floor AFTER DELETE ON schedule_receipt
        WHEN OLD.source_event_id=printf('%064x',1) BEGIN
            UPDATE schedule_binding_lifecycle SET occurrence_floor='2027-01-02T00:00:00.000Z';
        END;",
    )
    .unwrap();
    let before = state(&db);
    let receipt = row(TASK, "occurrence", EARLY, LATE);
    // The speculative floor is rolled back, so it cannot prove a durable gap.
    assert_eq!(send(&store, 0, &receipt), "conflict");
    let mut changed = receipt;
    changed["code"] = json!("different");
    assert_eq!(send(&store, 0, &changed), "conflict");
    assert_eq!(state(&db), before);
    let floor: String = db
        .query_row(
            "SELECT occurrence_floor FROM schedule_binding_lifecycle",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(floor.is_empty());
}
