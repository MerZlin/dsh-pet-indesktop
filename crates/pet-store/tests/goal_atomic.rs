//! One transaction for a continuation's goal revision and turn row.
//!
//! The old admission wrote the goal, then the turn lifecycle wrote the turn. A crash or a
//! refused second write left a paid goal attempt with no turn to settle. This test drives
//! the store primitive directly: a trigger refuses the turn insert and the goal write must
//! roll back with it.

use pet_store::goals::{self, TurnStart};
use pet_store::schema;
use serde_json::json;

#[test]
fn a_refused_turn_insert_rolls_back_the_goal_revision_and_turn() {
    let root = std::env::temp_dir().join(format!(
        "pet-goal-atomic-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).unwrap();
    let mut connection = rusqlite::Connection::open(schema::db_path(&root)).unwrap();
    connection.execute_batch(schema::SCHEMA_SQL).unwrap();
    goals::ensure_schema(&connection).unwrap();

    connection
        .execute_batch(
            "CREATE TRIGGER fail_turn_start BEFORE INSERT ON turns \
             BEGIN SELECT RAISE(ABORT, 'turn start blocked'); END;",
        )
        .unwrap();

    let document = json!({"workspaceId":"workspace:test","goalId":"goal:atomic"});
    let refused = goals::save_with_turn_start(
        &mut connection,
        "goal:atomic",
        None,
        "mutation:atomic",
        document.clone(),
        TurnStart {
            turn_id: "turn:atomic",
            session_id: "session:test",
            branch_id: "branch:main",
            submission_id: Some("submission:atomic"),
            started_at: "2026-01-01T00:00:00.000Z",
        },
    );
    assert!(refused.is_err(), "the blocked turn must fail the admission");
    assert!(
        goals::read(&connection, "goal:atomic").unwrap().is_none(),
        "the goal row must roll back with the turn row"
    );
    let turns: i64 = connection
        .query_row("SELECT COUNT(*) FROM turns", [], |row| row.get(0))
        .unwrap();
    assert_eq!(turns, 0);

    connection
        .execute_batch("DROP TRIGGER fail_turn_start;")
        .unwrap();
    let saved = goals::save_with_turn_start(
        &mut connection,
        "goal:atomic",
        None,
        "mutation:atomic",
        document,
        TurnStart {
            turn_id: "turn:atomic",
            session_id: "session:test",
            branch_id: "branch:main",
            submission_id: Some("submission:atomic"),
            started_at: "2026-01-01T00:00:00.000Z",
        },
    )
    .unwrap();
    assert!(saved);
    assert!(goals::read(&connection, "goal:atomic").unwrap().is_some());
    let turns: i64 = connection
        .query_row(
            "SELECT COUNT(*) FROM turns WHERE turn_id='turn:atomic'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(turns, 1);
    drop(connection);
    let _ = std::fs::remove_dir_all(root);
}
