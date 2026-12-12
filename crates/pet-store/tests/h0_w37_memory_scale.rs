//! H0-W37 §16.2: the memory scale gate.
//!
//! The two existing memory files are single-scenario: each proves one rule with one row, which is
//! the right shape for a rule and the wrong shape for a gate. §16.2 asks for a size the rules have
//! to survive together — sixty facts, three sessions crossed with two personas, a hundred
//! concurrent writes — so this file writes at that size and asserts on the same store.
//!
//! * `sixty_facts_across_four_scopes_filter_limit_and_order_stably` — 60 entries over the four
//!   scopes: each scope filter returns its own 15 and nothing else, `limit` cuts at the number
//!   asked for and reports the cut, and the same question asked twice returns the same order.
//! * `three_sessions_by_two_personas_share_a_persona_and_nothing_else` — six persona facts written
//!   from three sessions and two personas, plus one session note per session: a persona fact is
//!   visible from every session (it is the persona's, not the session's), the other persona's rows
//!   never appear, and a session note is visible only inside its own session.
//! * `a_hundred_concurrent_writes_land_once_each` — 100 threads write through the real
//!   `memory_mutate` at once, released by a barrier: 100 distinct facts all land (100 rows, 100
//!   change rows), and 100 writers adding the *same* fact merge into one row whose revision walks
//!   1..=100 exactly once — no lost update, no duplicate, and the unique index still holding.
//!
//! The fourth §16.2 item — three real bidirectional memory chains — is **not** here: a chain is a
//! model turn that writes a fact, a later turn that recalls it and a user who corrects it, so it
//! needs a real provider; the one real-turn driver in this tree is `eval/lanes/fx1/run_scenario.py`
//! and it is not a unit test. Faking it with a scripted provider would prove the fixture, not the
//! chain, so it is left to that lane and reported as not done rather than faked here.
//!
//! No `sleep` is used to order anything: threads meet at a [`Barrier`] and results come back over a
//! channel, so the case is a race that either happened or did not.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::{mpsc, Arc, Barrier};

use pet_store::memory::{
    MemoryDraft, MemoryKind, MemoryMutation, MemoryMutationOutcome, MemoryOperation, MemoryOrigin,
    MemoryQuery, MemoryScope, SourceRef,
};
use pet_store::{Store, StoreOptions};

const USER: &str = "user:owner";
const WS_A: &str = "workspace:aaaaaaaaaaaaaaaa";
const PERSONA_CAT: &str = "persona:cat";
const PERSONA_DOG: &str = "persona:dog";
const SESSIONS: [&str; 3] = ["session:s1", "session:s2", "session:s3"];

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-store-memory-scale-{label}-{}-{}",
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

/// A draft whose single source is one session, which is how a caller says "this came from here"
/// without that session owning the row.
fn draft(scope: MemoryScope, scope_id: &str, text: &str, session: &str) -> MemoryDraft {
    MemoryDraft {
        scope,
        scope_id: scope_id.to_string(),
        kind: MemoryKind::Fact,
        text: text.to_string(),
        origin: MemoryOrigin::ExplicitUser,
        source_refs: vec![SourceRef {
            engine: "chat".to_string(),
            session_id: Some(session.to_string()),
            turn_id: None,
            event_id: None,
            file_id: None,
            source_digest: None,
            observed_at: None,
        }],
        subject_key: None,
        predicate_key: None,
        valid_from: None,
        valid_until: None,
        pinned: false,
        observed_at: None,
        source_digest: None,
        source_path: None,
    }
}

fn add(store: &Store, mutation_id: &str, draft: MemoryDraft) -> MemoryMutationOutcome {
    store
        .memory_mutate(MemoryMutation {
            mutation_id: mutation_id.to_string(),
            user_profile_id: USER.to_string(),
            expected_revision: None,
            operation: MemoryOperation::Add,
            draft: Some(draft),
        })
        .expect("mutation runs")
}

fn entry_of(outcome: MemoryMutationOutcome) -> pet_store::memory::MemoryEntry {
    match outcome {
        MemoryMutationOutcome::Applied(entry) | MemoryMutationOutcome::Merged { entry, .. } => {
            entry
        }
        other => panic!("expected a written entry, got {other:?}"),
    }
}

/// One query, with every selector spelled out: `None` is "do not look there", which is the only
/// way a non-user scope becomes visible.
struct Ask<'a> {
    scope: Option<MemoryScope>,
    workspace: Option<&'a str>,
    persona: Option<&'a str>,
    session: Option<&'a str>,
    text: Option<&'a str>,
    limit: u32,
}

impl Default for Ask<'_> {
    fn default() -> Ask<'static> {
        Ask {
            scope: None,
            workspace: None,
            persona: None,
            session: None,
            text: None,
            limit: 50,
        }
    }
}

fn ask(store: &Store, request: Ask<'_>) -> pet_store::memory::MemoryQueryResult {
    store
        .memory_query(MemoryQuery {
            user_profile_id: USER.to_string(),
            scope: request.scope,
            workspace_id: request.workspace.map(str::to_string),
            persona_id: request.persona.map(str::to_string),
            session_id: request.session.map(str::to_string),
            text: request.text.map(str::to_string),
            limit: request.limit,
            include_archived: false,
        })
        .expect("query runs")
}

fn texts(store: &Store, request: Ask<'_>) -> Vec<String> {
    ask(store, request)
        .entries
        .into_iter()
        .map(|entry| entry.text)
        .collect()
}

// ---------------------------------------------------------------------------
// 1. sixty facts over the four scopes
// ---------------------------------------------------------------------------

#[test]
fn sixty_facts_across_four_scopes_filter_limit_and_order_stably() {
    let root = temp_root("sixty");
    let store = open(&root);

    // 15 per scope: the number is the size, the four scopes are the point. Every text is distinct,
    // so nothing here merges and the row count is the write count.
    const SESSION_ONE: &str = SESSIONS[0];
    let plans: [(MemoryScope, &str, &str); 4] = [
        (MemoryScope::User, USER, "用户事实"),
        (MemoryScope::Workspace, WS_A, "工作区事实"),
        (MemoryScope::Persona, PERSONA_CAT, "角色事实"),
        (MemoryScope::Session, SESSION_ONE, "会话事实"),
    ];
    let mut written = 0;
    for (scope, scope_id, prefix) in plans {
        for index in 0..15 {
            let text = format!("{prefix} {index:02}");
            let outcome = add(
                &store,
                &format!("{}-{index}", scope.as_str()),
                draft(scope, scope_id, &text, SESSION_ONE),
            );
            assert_eq!(
                entry_of(outcome).revision,
                1,
                "a first write of new text is revision 1"
            );
            written += 1;
        }
    }
    assert_eq!(written, 60, "the fixture is sixty facts, not fewer");

    // All four scopes named: sixty rows, nothing cut.
    let all = ask(
        &store,
        Ask {
            workspace: Some(WS_A),
            persona: Some(PERSONA_CAT),
            session: Some(SESSION_ONE),
            limit: 200,
            ..Ask::default()
        },
    );
    assert_eq!(all.entries.len(), 60, "every fact is visible when named");
    assert_eq!(all.truncated, 0, "nothing was cut: {all:?}");
    assert_eq!(
        all.scopes,
        vec![
            MemoryScope::User,
            MemoryScope::Workspace,
            MemoryScope::Persona,
            MemoryScope::Session
        ],
        "the answer says which scopes it looked in"
    );

    // One scope at a time: 15 rows, and every row really is in that scope.
    for (scope, scope_id, prefix) in plans {
        let filtered = ask(
            &store,
            Ask {
                scope: Some(scope),
                workspace: Some(WS_A),
                persona: Some(PERSONA_CAT),
                session: Some(SESSION_ONE),
                limit: 200,
                ..Ask::default()
            },
        );
        assert_eq!(
            filtered.entries.len(),
            15,
            "the {scope:?} filter must return its own 15 and nothing else: {:?}",
            filtered
                .entries
                .iter()
                .map(|entry| entry.text.clone())
                .collect::<Vec<_>>()
        );
        assert_eq!(filtered.scopes, vec![scope]);
        for entry in &filtered.entries {
            assert_eq!(entry.scope, scope, "a filter is not a hint: {entry:?}");
            assert_eq!(
                entry.scope_id, scope_id,
                "the rows are the ones written to this identity: {entry:?}"
            );
            assert!(
                entry.text.starts_with(prefix),
                "the {scope:?} rows are its own: {entry:?}"
            );
        }
    }

    // A scope whose identity was not named is not looked at at all — the rule the whole file
    // rests on, at this size: naming no workspace must not mean "all workspaces".
    let unnamed = ask(
        &store,
        Ask {
            limit: 200,
            ..Ask::default()
        },
    );
    assert_eq!(
        unnamed.entries.len(),
        15,
        "without a workspace, a persona and a session, only the user's own facts are visible"
    );
    assert!(unnamed
        .entries
        .iter()
        .all(|entry| entry.scope == MemoryScope::User));

    // `limit` cuts where it was told to and says so.
    let page = ask(
        &store,
        Ask {
            workspace: Some(WS_A),
            persona: Some(PERSONA_CAT),
            session: Some(SESSION_ONE),
            limit: 7,
            ..Ask::default()
        },
    );
    assert_eq!(page.entries.len(), 7, "the limit is the number asked for");
    assert_eq!(
        page.truncated, 53,
        "60 visible, 7 shown ⇒ 53 cut, said out loud: {page:?}"
    );
    // …and what it showed is the first seven of the same answer, not a different ordering.
    let ids = |result: &pet_store::memory::MemoryQueryResult| -> Vec<String> {
        result
            .entries
            .iter()
            .map(|entry| entry.id.clone())
            .collect()
    };
    assert_eq!(
        ids(&page),
        ids(&all)[..7].to_vec(),
        "a cut answer is the head of the whole answer"
    );

    // The same question twice is the same answer twice: ordering is a property of the data, not
    // of the query that happened to run.
    let mut seen = BTreeSet::new();
    for _ in 0..3 {
        let pass = ask(
            &store,
            Ask {
                workspace: Some(WS_A),
                persona: Some(PERSONA_CAT),
                session: Some(SESSION_ONE),
                limit: 200,
                ..Ask::default()
            },
        );
        seen.insert(ids(&pass).join("|"));
    }
    assert_eq!(
        seen.len(),
        1,
        "three identical queries returned three different orders: {seen:?}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. three sessions × two personas
// ---------------------------------------------------------------------------

#[test]
fn three_sessions_by_two_personas_share_a_persona_and_nothing_else() {
    let root = temp_root("sessions-personas");
    let store = open(&root);

    // Six persona facts: every persona writes once from every session.
    let mut index = 0;
    for persona in [PERSONA_CAT, PERSONA_DOG] {
        for session in SESSIONS {
            let text = format!("{persona} 在 {session} 写下的事");
            add(
                &store,
                &format!("persona-{index}"),
                draft(MemoryScope::Persona, persona, &text, session),
            );
            index += 1;
        }
    }
    // Three session notes, one per session.
    for session in SESSIONS {
        add(
            &store,
            &format!("note-{session}"),
            draft(
                MemoryScope::Session,
                session,
                &format!("{session} 的笔记"),
                session,
            ),
        );
    }

    // The middle session, the cat: the cat's three facts (one of them written *from this very
    // session*, the other two from the sessions next door) plus only this session's note.
    let from_s2 = texts(
        &store,
        Ask {
            persona: Some(PERSONA_CAT),
            session: Some("session:s2"),
            limit: 200,
            ..Ask::default()
        },
    );
    assert_eq!(from_s2.len(), 4, "{from_s2:?}");
    for expected in [
        "persona:cat 在 session:s1 写下的事",
        "persona:cat 在 session:s2 写下的事",
        "persona:cat 在 session:s3 写下的事",
        "session:s2 的笔记",
    ] {
        assert!(
            from_s2.contains(&expected.to_string()),
            "a persona fact is the persona's, not the session's: {expected:?} is missing from \
             {from_s2:?}"
        );
    }
    // The other persona never appears, and neither do the other sessions' notes.
    for absent in [
        "persona:dog 在 session:s1 写下的事",
        "persona:dog 在 session:s2 写下的事",
        "persona:dog 在 session:s3 写下的事",
        "session:s1 的笔记",
        "session:s3 的笔记",
    ] {
        assert!(
            !from_s2.contains(&absent.to_string()),
            "{absent:?} must not be visible from persona:cat / session:s2: {from_s2:?}"
        );
    }

    // The same question as the dog gives the mirror answer, and the two persona sets are disjoint.
    // The one row the two answers share is the session note: a note belongs to the session, not to
    // the persona, so both personas talking in this session see it — pinned below rather than
    // described here.
    let dog = texts(
        &store,
        Ask {
            persona: Some(PERSONA_DOG),
            session: Some("session:s2"),
            limit: 200,
            ..Ask::default()
        },
    );
    assert_eq!(dog.len(), 4, "{dog:?}");
    assert!(
        dog.contains(&"session:s2 的笔记".to_string()),
        "a session note is the session's, so it is visible whatever persona asks: {dog:?}"
    );

    let persona_rows = |persona: &str| -> BTreeSet<String> {
        texts(
            &store,
            Ask {
                scope: Some(MemoryScope::Persona),
                persona: Some(persona),
                session: Some("session:s2"),
                limit: 200,
                ..Ask::default()
            },
        )
        .into_iter()
        .collect()
    };
    let cat_only = persona_rows(PERSONA_CAT);
    let dog_only = persona_rows(PERSONA_DOG);
    assert_eq!(cat_only.len(), 3, "{cat_only:?}");
    assert_eq!(dog_only.len(), 3, "{dog_only:?}");
    assert!(
        cat_only.is_disjoint(&dog_only),
        "two personas shared a row: {cat_only:?} vs {dog_only:?}"
    );

    // A session note is visible only inside its own session — checked for all three, so a rule
    // that held for one pair cannot pass as the rule.
    for (session, other) in [
        ("session:s1", ["session:s2", "session:s3"]),
        ("session:s2", ["session:s1", "session:s3"]),
        ("session:s3", ["session:s1", "session:s2"]),
    ] {
        let own = format!("{session} 的笔记");
        let here = texts(
            &store,
            Ask {
                persona: Some(PERSONA_CAT),
                session: Some(session),
                limit: 200,
                ..Ask::default()
            },
        );
        assert!(
            here.contains(&own),
            "{own:?} is missing from its own session"
        );
        for elsewhere in other {
            let there = texts(
                &store,
                Ask {
                    persona: Some(PERSONA_CAT),
                    session: Some(elsewhere),
                    limit: 200,
                    ..Ask::default()
                },
            );
            assert!(
                !there.contains(&own),
                "{own:?} leaked into {elsewhere}: {there:?}"
            );
        }
    }

    // Nothing in this fixture is a user fact, so a query that names neither persona nor session
    // sees nothing — nine rows written, zero shared.
    let shared = ask(
        &store,
        Ask {
            limit: 200,
            ..Ask::default()
        },
    );
    assert!(
        shared.entries.is_empty(),
        "persona and session facts are never promoted to the shared profile: {shared:?}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. a hundred concurrent writes
// ---------------------------------------------------------------------------

/// Releases `count` writer threads through one barrier and collects their answers in order.
///
/// No sleep, no polling: the barrier is the release, the channel is the join. A writer that
/// panics or errors comes back as an `Err` so the failure names the writer.
fn race<F>(count: usize, run: F) -> Vec<Result<MemoryMutationOutcome, String>>
where
    F: Fn(usize) -> Result<MemoryMutationOutcome, String> + Send + Sync + 'static,
{
    let gate = Arc::new(Barrier::new(count + 1));
    let run = Arc::new(run);
    let (done, collected) = mpsc::channel::<(usize, Result<MemoryMutationOutcome, String>)>();
    let mut writers = Vec::with_capacity(count);
    for index in 0..count {
        let gate = Arc::clone(&gate);
        let run = Arc::clone(&run);
        let done = done.clone();
        writers.push(std::thread::spawn(move || {
            gate.wait();
            let outcome = run(index);
            let _ = done.send((index, outcome));
        }));
    }
    drop(done);
    // The writers are all parked on the barrier; releasing it here is what makes them concurrent
    // instead of merely fast.
    gate.wait();
    for writer in writers {
        writer.join().expect("writer thread");
    }
    let mut outcomes: Vec<(usize, Result<MemoryMutationOutcome, String>)> =
        collected.iter().collect();
    outcomes.sort_by_key(|(index, _)| *index);
    assert_eq!(
        outcomes.len(),
        count,
        "every writer has to report: a silent one is a lost write"
    );
    outcomes.into_iter().map(|(_, outcome)| outcome).collect()
}

#[test]
fn a_hundred_concurrent_writes_land_once_each() {
    let root = temp_root("hundred");
    let store = open(&root);

    // Phase 1 — 100 different facts, written at the same moment. Every one has to land once.
    let distinct = {
        let store = store.clone();
        race(100, move |index| {
            let text = format!("并发事实 {index:03}");
            store
                .memory_mutate(MemoryMutation {
                    mutation_id: format!("distinct-{index}"),
                    user_profile_id: USER.to_string(),
                    expected_revision: None,
                    operation: MemoryOperation::Add,
                    draft: Some(draft(MemoryScope::User, USER, &text, "session:s1")),
                })
                .map_err(|error| format!("writer {index}: {error}"))
        })
    };
    let mut distinct_writes = 0usize;
    for (index, outcome) in distinct.into_iter().enumerate() {
        let outcome = outcome.unwrap_or_else(|failure| panic!("the write was refused: {failure}"));
        match outcome {
            MemoryMutationOutcome::Applied(entry) => {
                assert_eq!(entry.text, format!("并发事实 {index:03}"));
                assert_eq!(entry.revision, 1, "a distinct fact is written once");
                distinct_writes += 1;
            }
            other => panic!("writer {index} did not write a new row: {other:?}"),
        }
    }
    let landed = ask(
        &store,
        Ask {
            scope: Some(MemoryScope::User),
            limit: 500,
            ..Ask::default()
        },
    );
    assert_eq!(
        landed.entries.len(),
        100,
        "100 concurrent writes ⇒ 100 rows, not {}",
        landed.entries.len()
    );
    assert_eq!(landed.truncated, 0);
    let ids: BTreeSet<&str> = landed
        .entries
        .iter()
        .map(|entry| entry.id.as_str())
        .collect();
    assert_eq!(ids.len(), 100, "two facts share an id: {ids:?}");
    for entry in &landed.entries {
        assert_eq!(
            store
                .memory_changes(USER, &entry.id)
                .expect("changes")
                .len(),
            1,
            "one write leaves one change row: {entry:?}"
        );
    }

    // Phase 2 — 100 writers add the *same* fact at the same moment. That is the case where a
    // lost update would hide: every writer but the first merges, and the merged revision has to
    // climb by exactly one per writer.
    let text = "并发的同一条事实";
    let merged = {
        let store = store.clone();
        let text = text.to_string();
        race(100, move |index| {
            store
                .memory_mutate(MemoryMutation {
                    mutation_id: format!("same-{index}"),
                    user_profile_id: USER.to_string(),
                    expected_revision: None,
                    operation: MemoryOperation::Add,
                    draft: Some(draft(MemoryScope::User, USER, &text, "session:s1")),
                })
                .map_err(|error| format!("writer {index}: {error}"))
        })
    };
    let mut revisions = BTreeSet::new();
    let mut created = 0;
    for (index, outcome) in merged.into_iter().enumerate() {
        let outcome = outcome.unwrap_or_else(|failure| panic!("the write was refused: {failure}"));
        let entry = match outcome {
            MemoryMutationOutcome::Applied(entry) => {
                created += 1;
                entry
            }
            MemoryMutationOutcome::Merged { entry, .. } => entry,
            other => panic!("writer {index} neither created nor merged: {other:?}"),
        };
        assert_eq!(entry.text, text);
        revisions.insert(entry.revision);
    }
    assert_eq!(
        created, 1,
        "exactly one writer creates the row; the other 99 merge into it"
    );
    assert_eq!(
        revisions,
        (1..=100).collect::<BTreeSet<u64>>(),
        "the merged revision has to walk 1..=100 exactly once — a gap is a lost write and a \
         repeat is two writers given the same revision: {revisions:?}"
    );

    // One row, at revision 100: the unique index still holds under the race, so the merges did not
    // insert siblings.
    let same = ask(
        &store,
        Ask {
            scope: Some(MemoryScope::User),
            text: Some(text),
            limit: 500,
            ..Ask::default()
        },
    );
    assert_eq!(
        same.entries.len(),
        1,
        "a hundred writers, one row: {same:?}"
    );
    let entry = same.entries[0].clone();
    assert_eq!(entry.revision, 100, "100 writes ⇒ revision 100: {entry:?}");

    // Every write left its own change row, newest first, with no mutation id reused.
    let changes = store.memory_changes(USER, &entry.id).expect("changes");
    assert_eq!(changes.len(), 100, "one change row per landed write");
    let mutation_ids: BTreeSet<&str> = changes
        .iter()
        .map(|change| change.mutation_id.as_str())
        .collect();
    assert_eq!(mutation_ids.len(), 100, "a mutation id wrote twice");
    assert_eq!(
        changes
            .iter()
            .map(|change| change.revision)
            .collect::<Vec<u64>>(),
        (1..=100).rev().collect::<Vec<u64>>(),
        "the ledger walks the revisions back from the newest"
    );
    assert_eq!(
        changes
            .iter()
            .filter(|change| change.operation == "add")
            .count(),
        100,
        "every merge is recorded as the add it was"
    );

    // Phase 1's hundred rows are untouched by phase 2: 101 rows in the scope, one of them merged.
    let total = ask(
        &store,
        Ask {
            scope: Some(MemoryScope::User),
            limit: 500,
            ..Ask::default()
        },
    );
    assert_eq!(
        total.entries.len(),
        101,
        "100 distinct facts plus the one merged fact"
    );
    println!(
        "scale: phase-1 writes landed = {distinct_writes}/100 (rows after phase 1 = 100); \
         phase-2 same-fact writers = 100, created = {created}, merged = {}, \
         revisions = {}..={}, change rows = {}, rows after phase 2 = {}",
        100 - created,
        revisions.iter().next().unwrap_or(&0),
        revisions.iter().next_back().unwrap_or(&0),
        changes.len(),
        total.entries.len()
    );

    let _ = std::fs::remove_dir_all(&root);
}
