//! Exercise settled tools and count durable notes, not copies replayed on later requests.
use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, FinishReason, TerminalState};
use pet_kernel::paths::display_path;
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::progress::ProgressLimits;
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, SteeringInput,
    SteeringQueue, SteeringReceipt, SteeringStatus, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:narrowing";
const INSTANCE: &str = "instance:narrowing";
const SESSION: &str = "session:narrowing";
const BRANCH: &str = "branch:narrowing";
const MARK: &str = "Attention narrowing";
const CONTENT: &str = "check the whole deliverable, keeping the implementation requirements visible: use real ray tracing and global illumination, add a visible top light shaft, implement SSR reflections between the ground and the subject, use procedural 4K materials, keep the white environment, and preserve the exact interaction requirements; SSR reflection and 4K procedural materials must remain implemented";

/// The scripted model. One request pops one tool call; the optional plan offers a real user
/// correction into the turn's steering queue just before a chosen request returns.
struct Script {
    calls: Mutex<VecDeque<Vec<ToolCallDraft>>>,
    requests: AtomicU64,
    steer: Mutex<Option<(Arc<SharedSteering>, u64, SteeringInput)>>,
}

impl Provider for Script {
    fn provider_id(&self) -> &str {
        "provider:narrowing"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits::declared(131_072, 4_096).unwrap())
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.model_limits()?,
            CapabilityState::Unsupported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        _: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let request = self.requests.fetch_add(1, Ordering::Relaxed) + 1;
            let due = self
                .steer
                .lock()
                .unwrap()
                .as_ref()
                .is_some_and(|(_, at, _)| *at == request);
            if due {
                let (queue, _, input) = self.steer.lock().unwrap().take().unwrap();
                assert!(queue.offer(input), "the correction is admitted");
            }
            let calls = self.calls.lock().unwrap().pop_front().unwrap_or_default();
            let (finish_reason, text) = if calls.is_empty() {
                sink.on_text("delivered");
                (FinishReason::Stop, "delivered")
            } else {
                for draft in &calls {
                    sink.on_tool_call(draft.clone());
                }
                (FinishReason::ToolUse, "")
            };
            let usage = Usage::reported(10, 5);
            sink.on_usage(usage.clone());
            Ok(ProviderOutcome {
                finish_reason,
                usage,
                text: text.to_owned(),
                reasoning: String::new(),
                tool_calls: calls,
                attempts: 1,
            })
        })
    }
}

fn call(tool: &str, arguments: Value) -> ToolCallDraft {
    ToolCallDraft {
        call_index: 0,
        tool_name: tool.to_owned(),
        arguments,
    }
}

fn plan(id: &str, status: &str) -> ToolCallDraft {
    call(
        "plan.update",
        json!({"items":[{"id":id,"text":"private detail","status":status}]}),
    )
}

fn reads(dir: &Path, count: usize) -> Vec<ToolCallDraft> {
    reads_from(dir, 0, count)
}

fn reads_from(dir: &Path, offset: usize, count: usize) -> Vec<ToolCallDraft> {
    (offset..offset + count)
        .map(|i| {
            let path = dir.join(format!("input-{i}.txt"));
            std::fs::write(&path, "input").unwrap();
            call("fs.read", json!({"path":display_path(&path)}))
        })
        .collect()
}

async fn notes(
    fish: bool,
    script: impl FnOnce(&Path) -> Vec<ToolCallDraft>,
) -> Vec<(usize, String)> {
    notes_with_steering(fish, script, None).await.0
}

/// Runs one real turn and returns `(notes, steering text)`.
///
/// `steering = Some((request, text))` offers a real user correction into the turn's own
/// queue just before that model request returns, so the runner admits it at the start of
/// the next round — the path a person's mid-turn message takes.
async fn notes_with_steering(
    fish: bool,
    script: impl FnOnce(&Path) -> Vec<ToolCallDraft>,
    steering: Option<(u64, &str)>,
) -> (Vec<(usize, String)>, Option<String>) {
    run_script(fish, script, steering, |_, calls| {
        calls.into_iter().map(|call| vec![call]).collect()
    })
    .await
}

async fn notes_from_batches(
    script: impl FnOnce(&Path) -> Vec<Vec<ToolCallDraft>>,
) -> Vec<(usize, String)> {
    run_script(false, script, None, |_, batches| batches)
        .await
        .0
}

async fn run_script<T>(
    fish: bool,
    script: impl FnOnce(&Path) -> T,
    steering: Option<(u64, &str)>,
    batches: impl FnOnce(&Path, T) -> Vec<Vec<ToolCallDraft>>,
) -> (Vec<(usize, String)>, Option<String>) {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-narrowing-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    let dir = root.join("workspace");
    std::fs::create_dir_all(&dir).unwrap();
    let calls = batches(&dir, script(&dir));
    let count = calls.iter().map(Vec::len).sum::<usize>() as u64;
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let identity = Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn("turn:narrowing");
    let submission_id = "submission:narrowing";
    let key = DedupKey::from_identity(&identity, submission_id);
    let content = CONTENT;
    let payload = json!({"text":content});
    let AcceptOutcome::New(receipt) = store
        .accept_submission(&key, &payload, &pet_store::derive_receipt_id(&key), None)
        .unwrap()
    else {
        panic!("fresh submission")
    };
    let steering_queue = Arc::new(SharedSteering::new());
    let steering_text = steering.map(|(at, text)| (at, text.to_owned()));
    let steering = steering_text.as_ref().map(|(at, text)| {
        let id = "submission:narrowing-steering";
        let payload = json!({"text": text});
        let key = DedupKey::from_identity(&identity, id);
        let receipt = match store
            .accept_submission(&key, &payload, &pet_store::derive_receipt_id(&key), None)
            .unwrap()
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("fresh steering submission"),
        };
        let accepted_at = receipt.accepted_at.clone();
        (
            Arc::clone(&steering_queue),
            *at,
            SteeringInput {
                submission_id: id.into(),
                receipt,
                text: text.clone(),
                steering_receipt: SteeringReceipt {
                    submission_id: id.into(),
                    accepted_at,
                    target_turn_id: Some("turn:narrowing".into()),
                    status: SteeringStatus::Accepted,
                    reason: None,
                },
            },
        )
    });
    let provider = Arc::new(Script {
        calls: Mutex::new(calls.into()),
        requests: AtomicU64::new(0),
        steer: Mutex::new(steering),
    });
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&dir),
        PolicyConfig::for_workspace(&display_path(&dir), 1)
            .journal_root(&display_path(&root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: provider.provider_id().to_owned(),
            model_id: "model:narrowing".to_owned(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            fish_school_enabled: fish,
            ..LoopConfig::default()
        },
    );
    let report = runner
        .run_turn(
            TurnRequest {
                identity,
                submission_id: submission_id.into(),
                receipt,
                payload_digest: pet_kernel::canonical::payload_digest(&payload).unwrap(),
                intent_kind: pet_kernel::IntentKind::UserMessage,
                source_kind: None,
                host_system: None,
                content: content.to_owned(),
                verification: None,
                attachments: Vec::new(),
            },
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(pet_loop::NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: steering_queue,
            },
        )
        .await
        .unwrap();
    assert_eq!(report.tool_executions, count, "{:?}", report.reason_codes);
    assert_eq!(
        report.answer, "delivered",
        "warnings must allow the final answer"
    );
    let mut results = 0;
    let mut notes = Vec::new();
    for event in store.read_all_events(SESSION, BRANCH).unwrap() {
        if event.category == Category::ToolResult {
            results += 1;
        }
        if event.category == Category::UserIntent {
            let digest = event.payload["contentRef"]["digest"].as_str().unwrap();
            let text = String::from_utf8(store.get_blob(digest).unwrap()).unwrap();
            let correction = steering_text
                .as_ref()
                .is_some_and(|(_, steer)| text == *steer);
            if text != content && !correction {
                notes.push((results, text));
            }
        }
    }
    drop(runner);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
    (notes, steering_text.map(|(_, text)| text))
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "requires Node.js on PATH"]
async fn alternating_script_writes_and_real_node_runs_converge() {
    let notes = notes(false, |dir| {
        let path = display_path(&dir.join("shot.js"));
        (3..30).flat_map(|i| [
            call("fs.write", json!({"path":path,"content":format!("console.log('shot {i}', process.argv[2]);")})),
            call("exec.run", json!({"program":"node", "args":["shot.js", format!("vol{i}")]})),
        ]).collect()
    }).await;
    assert_eq!(notes.len(), 1, "{notes:?}");
    assert_eq!(notes[0].0, 54);
    assert!(notes[0].1.contains("sequence") && notes[0].1.contains("27 rounds"));
}

#[tokio::test(flavor = "multi_thread")]
async fn same_target_with_changing_arguments_converges_once_at_fifty_four() {
    let notes = notes(false, |dir| {
        let path = dir.join("private.txt");
        std::fs::write(&path, "line\n".repeat(64)).unwrap();
        (1..=54)
            .map(|i| {
                call(
                    "fs.read",
                    json!({"path":display_path(&path),"startLine":i,"lineCount":1}),
                )
            })
            .collect()
    })
    .await;
    assert_eq!(notes.len(), 1, "{notes:?}");
    let (step, note) = &notes[0];
    assert_eq!(*step, 54);
    for part in [
        MARK,
        "fs.read",
        "54 times",
        "original goal",
        "undelivered",
        "accept",
        "criterion",
        "switch",
        "global re-anchor",
        "check the whole deliverable",
        "model request(s)",
        "tool execution(s)",
    ] {
        assert!(note.contains(part), "{note}");
    }
    assert!(
        note.contains("implement SSR reflections between the ground and the subject"),
        "{note}"
    );
    assert!(
        note.contains("SSR reflection and 4K procedural materials must remain implemented"),
        "{note}"
    );
    assert!(!note.contains("private") && !note.contains("task.spawn"));
    assert!(
        !(note.contains("finish the whole delivery")
            && note.contains("finish with the remaining gap")),
        "one note must not carry opposing delivery instructions: {note}"
    );
    assert!(note.contains(pet_loop::DIMINISHING_RETURNS_GUIDANCE));
}

#[tokio::test(flavor = "multi_thread")]
async fn writes_and_edits_share_one_convergence_focus_at_forty_five() {
    let notes = notes(true, |dir| {
        let path = display_path(&dir.join("private.js"));
        let mut calls = vec![call("fs.write", json!({"path":path,"content":"v0"}))];
        calls.extend((1..=59).map(|i| {
            call(
                "fs.edit",
                json!({"path":path,"oldText":format!("v{}",i-1),"newText":format!("v{i}")}),
            )
        }));
        calls
    })
    .await;
    let warnings: Vec<_> = notes.iter().filter(|(_, n)| n.contains(MARK)).collect();
    assert_eq!(warnings.len(), 1, "{notes:?}");
    let (step, note) = &warnings[0];
    assert_eq!(*step, 45);
    assert!(
        note.contains("same path") && note.contains("45 times"),
        "{note}"
    );
    assert!(
        note.contains("Restate the original goal and check what remains undelivered"),
        "fish-on narrowing uses the same goal-check remedy as non-fish narrowing: {note}"
    );
    assert!(
        !note.contains("task.spawn") && !note.to_lowercase().contains("reviewer"),
        "fish-on narrowing must not push spawning a reviewer: {note}"
    );
    assert!(!note.contains("private"));
}

#[tokio::test(flavor = "multi_thread")]
async fn rotating_cycle_converges_once_at_twenty_seven_rounds() {
    let notes = notes(false, |dir| {
        reads(dir, 28)
            .into_iter()
            .enumerate()
            .flat_map(|(i, read)| {
                [
                    read,
                    call(
                        "fs.write",
                        json!({"path":display_path(&dir.join(format!("out{i}"))),"content":"ok"}),
                    ),
                    call("fs.glob", json!({"pattern":format!("*{i}*")})),
                ]
            })
            .collect()
    })
    .await;
    let narrowing: Vec<_> = notes.iter().filter(|(_, n)| n.contains(MARK)).collect();
    assert_eq!(narrowing.len(), 1, "{notes:?}");
    assert_eq!(narrowing[0].0, 81);
    assert!(narrowing[0].1.contains("sequence") && narrowing[0].1.contains("27 rounds"));
}

#[tokio::test(flavor = "multi_thread")]
async fn ordinary_plan_dwell_rungs_stay_quiet() {
    let notes = notes(false, |dir| {
        let mut calls = vec![plan("first", "in_progress")];
        calls.extend(reads(dir, 5));
        calls.push(plan("second", "in_progress"));
        calls.extend(reads(dir, 14));
        calls
    })
    .await;
    assert!(
        notes.iter().all(|(_, note)| !note.contains(MARK)),
        "{notes:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn linear_plan_and_distinct_paths_stay_quiet() {
    let notes = notes(false, |dir| {
        let mut calls = vec![plan("first", "in_progress")];
        calls.extend(reads(dir, 11));
        calls.push(plan("second", "in_progress"));
        calls.extend(reads(dir, 7));
        calls.push(plan("second", "completed"));
        calls.extend(reads(dir, 13));
        calls
    })
    .await;
    assert!(notes.is_empty(), "{notes:?}");
}

/// Rewording the item that is already in progress, or reporting delivery checks beside it, is
/// the same focus. Only a real change of the in-progress item may restart the count.
#[tokio::test(flavor = "multi_thread")]
async fn restating_the_same_active_item_stays_quiet_before_convergence() {
    let notes = notes(false, |dir| {
        let mut calls = vec![plan("first", "in_progress")];
        calls.extend(reads(dir, 6));
        calls.push(call(
            "plan.update",
            json!({
                "items":[{"id":"first","text":"read every input file in full","status":"in_progress"}],
                "deliveryChecks":[{"id":"c1","requirement":"inputs are understood","status":"addressed","evidence":"read six files"}]
            }),
        ));
        calls.extend(reads_from(dir, 6, 12));
        calls
    })
    .await;
    assert!(
        notes.iter().all(|(_, note)| !note.contains(MARK)),
        "{notes:?}"
    );
}

/// Completing a different item keeps accrual on the active item without emitting an ordinary note.
#[tokio::test(flavor = "multi_thread")]
async fn completing_another_item_keeps_the_active_items_dwell() {
    let notes = notes(false, |dir| {
        let mut calls = vec![call(
            "plan.update",
            json!({"items":[
                {"id":"first","text":"private detail","status":"in_progress"},
                {"id":"second","text":"a later step","status":"pending"}
            ]}),
        )];
        calls.extend(reads(dir, 6));
        calls.push(call(
            "plan.update",
            json!({"items":[
                {"id":"first","text":"private detail","status":"in_progress"},
                {"id":"second","text":"a later step","status":"completed"}
            ]}),
        ));
        calls.extend(reads_from(dir, 6, 20));
        calls
    })
    .await;
    assert!(
        notes.iter().all(|(_, note)| !note.contains(MARK)),
        "{notes:?}"
    );
}

/// A parallel in-progress row pauses accrual and stays quiet on the default path.
#[tokio::test(flavor = "multi_thread")]
async fn ambiguous_plan_states_pause_without_emitting_ordinary_notes() {
    let notes = notes(false, |dir| {
        let mut calls = vec![call(
            "plan.update",
            json!({"items":[{"id":"first","text":"work","status":"in_progress"}]}),
        )];
        calls.extend(reads(dir, 6));
        calls.push(call(
            "plan.update",
            json!({"items":[
                {"id":"first","text":"work","status":"in_progress"},
                {"id":"parallel","text":"other work","status":"in_progress"}
            ]}),
        ));
        calls.extend(reads_from(dir, 6, 20));
        calls.push(call(
            "plan.update",
            json!({"items":[{"id":"first","text":"work","status":"in_progress"}]}),
        ));
        calls.extend(reads_from(dir, 26, 6));
        calls
    })
    .await;
    assert!(
        notes.iter().all(|(_, note)| !note.contains(MARK)),
        "{notes:?}"
    );
}

/// Switching items and continuing ordinary work stays quiet on default rungs.
#[tokio::test(flavor = "multi_thread")]
async fn switching_the_in_progress_item_restarts_its_dwell() {
    let notes = notes(false, |dir| {
        let mut calls = vec![plan("first", "in_progress")];
        calls.extend(reads(dir, 40));
        calls.push(plan("second", "in_progress"));
        calls.extend(reads_from(dir, 40, 12));
        calls
    })
    .await;
    assert!(
        notes.iter().all(|(_, note)| !note.contains(MARK)),
        "{notes:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn identical_calls_leave_the_existing_repeat_reminders_in_charge() {
    let notes = notes(false, |dir| vec![reads(dir, 1).pop().unwrap(); 6]).await;
    assert!(
        notes.iter().any(|(_, n)| n.contains("Repeated")),
        "{notes:?}"
    );
    assert!(notes.iter().all(|(_, n)| !n.contains(MARK)), "{notes:?}");
}

#[tokio::test(flavor = "multi_thread")]
async fn four_churning_files_stay_quiet_on_ordinary_rungs() {
    let notes = notes(false, |dir| {
        (0..24).map(|i| call("fs.write",json!({
        "path":display_path(&dir.join(format!("file-{}",i%4))),"content":format!("v{i}")
    }))).collect()
    })
    .await;
    assert!(
        notes.iter().all(|(_, note)| !note.contains(MARK)),
        "{notes:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn one_file_churning_converges_once_and_never_climbs_again() {
    let notes = notes(false, |dir| {
        (0..50)
            .map(|i| {
                call(
                    "fs.write",
                    json!({"path":display_path(&dir.join("grind.js")),"content":format!("v{i}")}),
                )
            })
            .collect()
    })
    .await;
    let narrowing: Vec<_> = notes.iter().filter(|(_, n)| n.contains(MARK)).collect();
    assert_eq!(
        narrowing.len(),
        1,
        "one convergence note at 45 writes: {notes:?}"
    );
    assert_eq!(narrowing[0].0, 45);
    assert!(narrowing[0].1.contains("45 times"), "{}", narrowing[0].1);
}

/// Four targets crossing one threshold must not produce four byte-identical reminders, but
/// their real scale must survive: the last note names all four targets and twenty calls.
#[tokio::test(flavor = "multi_thread")]
async fn four_repeated_targets_keep_their_aggregate_without_identical_reminders() {
    let notes = notes(false, |dir| {
        let reads: Vec<_> = (0..4)
            .map(|i| {
                let path = dir.join(format!("input-{i}.txt"));
                std::fs::write(&path, "input").unwrap();
                call("fs.read", json!({"path": display_path(&path)}))
            })
            .collect();
        (0..5).flat_map(|_| reads.clone()).collect()
    })
    .await;
    let reminders: Vec<_> = notes
        .iter()
        .filter(|(_, note)| note.starts_with("Repeated call reminder:"))
        .collect();
    assert_eq!(reminders.len(), 4, "one new fact per target: {notes:?}");
    let unique: std::collections::HashSet<_> = reminders.iter().map(|(_, note)| note).collect();
    assert_eq!(
        unique.len(),
        reminders.len(),
        "no duplicate text: {notes:?}"
    );
    assert!(reminders[0].1.contains("5 times this turn"), "{notes:?}");
    assert!(
        reminders[3].1.contains("20 times across 4 argument sets")
            && reminders[3].1.contains("5 times per argument set"),
        "the aggregate preserves every target and call: {notes:?}"
    );
}

/// Deduplication is about the bytes, not the tool. The second cumulative ladder step (10)
/// says something the 5-step reminder did not, so both survive; only the repeats of the
/// same sentence collapse.
#[tokio::test(flavor = "multi_thread")]
async fn a_higher_count_still_reaches_the_model_after_deduplication() {
    let notes = notes(false, |dir| {
        let read = |name: &str| {
            let path = dir.join(name);
            std::fs::write(&path, "input").unwrap();
            call("fs.read", json!({"path": display_path(&path)}))
        };
        let (a, b) = (read("a.txt"), read("b.txt"));
        (0..10).flat_map(|_| [a.clone(), b.clone()]).collect()
    })
    .await;
    let reminders: Vec<_> = notes
        .iter()
        .filter(|(_, note)| note.starts_with("Repeated call reminder:"))
        .collect();
    let expected = [
        ("5 times this turn", "1"),
        (
            "10 times across 2 argument sets",
            "5 times per argument set",
        ),
        ("10 times this turn", "1"),
        (
            "20 times across 2 argument sets",
            "10 times per argument set",
        ),
    ];
    assert_eq!(reminders.len(), expected.len(), "{notes:?}");
    for ((_, note), (total, per_target)) in reminders.iter().zip(expected) {
        assert!(note.contains(total), "missing {total:?}: {note}");
        if per_target != "1" {
            assert!(note.contains(per_target), "missing {per_target:?}: {note}");
        }
    }
}

/// Two files, ten rounds of `[a, b]`: each target crosses the cumulative threshold at five,
/// and the pair crosses it again at ten.
fn two_files_ten_rounds(dir: &Path) -> Vec<ToolCallDraft> {
    let read = |name: &str| {
        let path = dir.join(name);
        std::fs::write(&path, "input").unwrap();
        call("fs.read", json!({"path": display_path(&path)}))
    };
    let (a, b) = (read("a.txt"), read("b.txt"));
    (0..10).flat_map(|_| [a.clone(), b.clone()]).collect()
}

fn five_call_reminders(notes: &[(usize, String)]) -> Vec<&String> {
    notes
        .iter()
        .map(|(_, note)| note)
        .filter(|note| {
            note.starts_with("Repeated call reminder:") && note.contains("5 times this turn")
        })
        .collect()
}

/// Without a correction the counts only climb, so the five-call sentence is injected once
/// however many targets cross it.
#[tokio::test(flavor = "multi_thread")]
async fn without_a_correction_the_same_reminder_text_stays_single() {
    let notes = notes(false, two_files_ten_rounds).await;
    assert_eq!(five_call_reminders(&notes).len(), 1, "{notes:?}");
    assert!(
        notes
            .iter()
            .any(|(_, note)| note.starts_with("Repeated call reminder:")
                && note.contains("10 times this turn")),
        "the next ladder step still arrives: {notes:?}"
    );
}

/// A real mid-turn correction is offered into the turn's own steering queue and admitted by
/// the runner like a person's message. It resets the counts the reminder names, so the
/// identical sentence is news again and must be injected a second time.
#[tokio::test(flavor = "multi_thread")]
async fn an_admitted_correction_reopens_the_same_reminder_text() {
    let correction = "check b.txt as well before you answer";
    let (notes, text) =
        notes_with_steering(false, two_files_ten_rounds, Some((10, correction))).await;
    assert_eq!(text.as_deref(), Some(correction));
    let reminders = five_call_reminders(&notes);
    assert_eq!(
        reminders.len(),
        2,
        "one before the correction, one after: {notes:?}"
    );
    assert_eq!(reminders[0], reminders[1], "the two are the same sentence");
    assert!(
        !notes
            .iter()
            .any(|(_, note)| note.starts_with("Repeated call reminder:")
                && note.contains("10 times this turn")),
        "the admitted correction reset the counts: {notes:?}"
    );
}

/// A scripted provider that answers work requests from one queue and stop-checkpoint
/// requests from another, and can offer a real machine steering input while it serves a
/// progress-warning checkpoint.
struct CheckpointScript {
    limits: ModelLimits,
    capabilities: ModelCapabilities,
    work: Mutex<VecDeque<ProviderOutcome>>,
    warning_replies: Mutex<VecDeque<String>>,
    closing_replies: Mutex<VecDeque<String>>,
    requests: Mutex<Vec<ProviderRequest>>,
    progress_checkpoints: AtomicU64,
    steering: Arc<SharedSteering>,
    machine_steer_on_progress_checkpoint: Mutex<Option<(u64, SteeringInput)>>,
}

impl Provider for CheckpointScript {
    fn provider_id(&self) -> &str {
        "provider:narrowing-checkpoint"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(self.capabilities)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
        Box::pin(async move {
            let outcome = if is_checkpoint_request(&request) {
                let trigger = checkpoint_trigger(&request).unwrap_or_default();
                let progress = !trigger.starts_with("the model proposed to stop");
                let reply = if progress {
                    let ordinal = self.progress_checkpoints.fetch_add(1, Ordering::SeqCst) + 1;
                    let inject = self
                        .machine_steer_on_progress_checkpoint
                        .lock()
                        .expect("steer script")
                        .as_ref()
                        .is_some_and(|(at, _)| *at == ordinal);
                    if inject {
                        let (_, input) = self
                            .machine_steer_on_progress_checkpoint
                            .lock()
                            .expect("steer script")
                            .take()
                            .expect("the scheduled machine steering");
                        assert!(
                            self.steering
                                .offer_continuation(&mut || Ok(input.clone()))
                                .expect("machine continuation offered"),
                            "the machine steering was queued during the checkpoint request"
                        );
                    }
                    self.warning_replies
                        .lock()
                        .expect("warning replies")
                        .pop_front()
                        .unwrap_or_else(|| {
                            r#"{"status":"blocked","reason":"unexpected extra progress checkpoint"}"#
                                .to_string()
                        })
                } else {
                    self.closing_replies
                        .lock()
                        .expect("closing replies")
                        .pop_front()
                        .unwrap_or_else(|| r#"{"status":"done","reason":"complete"}"#.to_string())
                };
                text_turn(&reply)
            } else {
                self.work
                    .lock()
                    .expect("work script")
                    .pop_front()
                    .unwrap_or_else(|| text_turn("unexpected work request"))
            };
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

impl CheckpointScript {
    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

fn tool_turn(draft: ToolCallDraft) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![draft],
        attempts: 1,
    }
}

fn text_turn(answer: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: answer.to_owned(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn checkpoint_trigger(request: &ProviderRequest) -> Option<&str> {
    request.messages.iter().find_map(|message| {
        message
            .text
            .split_once("Checkpoint trigger: ")
            .map(|(_, trigger)| trigger)
    })
}

fn is_checkpoint_request(request: &ProviderRequest) -> bool {
    request
        .messages
        .iter()
        .any(|message| message.text.contains("Act as the turn's stop checkpoint"))
}

fn progress_checkpoint_requests(requests: &[ProviderRequest]) -> Vec<&ProviderRequest> {
    requests
        .iter()
        .filter(|request| {
            checkpoint_trigger(request)
                .is_some_and(|trigger| !trigger.starts_with("the model proposed to stop"))
        })
        .collect()
}

fn request_text(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n")
}

fn progress_warning_note_count(events: &[pet_kernel::event::EventEnvelope]) -> usize {
    events
        .iter()
        .filter(|event| event.category == Category::UserIntent)
        .filter(|event| {
            event.payload["submissionId"]
                .as_str()
                .is_some_and(|id| id.contains("-progress-warning-"))
        })
        .count()
}

struct CheckpointRun {
    root: PathBuf,
    store: Store,
    steering: Arc<SharedSteering>,
    provider: Arc<CheckpointScript>,
    report: pet_loop::TurnReport,
    events: Vec<pet_kernel::event::EventEnvelope>,
}

impl CheckpointRun {
    fn cleanup(self) {
        let CheckpointRun { root, store, .. } = self;
        drop(store);
        let _ = std::fs::remove_dir_all(root);
    }
}

async fn run_checkpoint_script(
    label: &str,
    checkpoints: bool,
    progress: ProgressLimits,
    script: impl FnOnce(&Path) -> Vec<ProviderOutcome>,
    warning_replies: Vec<&str>,
    closing_replies: Vec<&str>,
    machine_steer: Option<(u64, &str)>,
) -> CheckpointRun {
    run_checkpoint_script_with_image_input(
        label,
        checkpoints,
        progress,
        script,
        warning_replies,
        closing_replies,
        (machine_steer, CapabilityState::Unsupported),
    )
    .await
}

async fn run_checkpoint_script_with_image_input(
    label: &str,
    checkpoints: bool,
    progress: ProgressLimits,
    script: impl FnOnce(&Path) -> Vec<ProviderOutcome>,
    warning_replies: Vec<&str>,
    closing_replies: Vec<&str>,
    steer_and_image: (Option<(u64, &str)>, CapabilityState),
) -> CheckpointRun {
    let (machine_steer, image_input) = steer_and_image;
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-narrowing-checkpoint-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    let dir = root.join("workspace");
    std::fs::create_dir_all(&dir).unwrap();
    let work = script(&dir);
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let turn_id = format!("turn:{label}");
    let identity = Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(&turn_id);
    let submission_id = format!("submission:{label}");
    let content = "grind one path and then report the result";
    let payload = json!({"text": content});
    let key = DedupKey::from_identity(&identity, &submission_id);
    let receipt = match store
        .accept_submission(&key, &payload, &pet_store::derive_receipt_id(&key), None)
        .unwrap()
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("fresh submission"),
    };
    let steering = Arc::new(SharedSteering::new());
    let machine_steer = machine_steer.map(|(at, text)| {
        let submission_id = format!("submission:{label}-machine-checkpoint-note");
        let payload = json!({"text": text});
        let key = DedupKey::from_identity(&identity, &submission_id);
        let receipt = match store
            .accept_submission(&key, &payload, &pet_store::derive_receipt_id(&key), None)
            .unwrap()
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("fresh machine steering"),
        };
        let steering_receipt = SteeringReceipt {
            submission_id: submission_id.clone(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: receipt.turn_id.clone(),
            status: SteeringStatus::Accepted,
            reason: None,
        };
        (
            at,
            SteeringInput {
                submission_id,
                receipt,
                text: text.to_owned(),
                steering_receipt,
            },
        )
    });
    let limits = ModelLimits::declared(131_072, 4_096).unwrap();
    let capabilities = ModelCapabilities::declared(
        limits,
        image_input,
        CapabilityState::Supported,
        CapabilityState::Unknown,
    );
    let provider = Arc::new(CheckpointScript {
        limits,
        capabilities,
        work: Mutex::new(work.into()),
        warning_replies: Mutex::new(
            warning_replies
                .into_iter()
                .map(str::to_owned)
                .collect::<VecDeque<_>>(),
        ),
        closing_replies: Mutex::new(
            closing_replies
                .into_iter()
                .map(str::to_owned)
                .collect::<VecDeque<_>>(),
        ),
        requests: Mutex::new(Vec::new()),
        progress_checkpoints: AtomicU64::new(0),
        steering: Arc::clone(&steering),
        machine_steer_on_progress_checkpoint: Mutex::new(machine_steer),
    });
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&dir),
        PolicyConfig::for_workspace(&display_path(&dir), 1)
            .journal_root(&display_path(&root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:narrowing-checkpoint".to_owned(),
            model_id: "model:narrowing-checkpoint".to_owned(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            turn_checkpoints: checkpoints,
            progress,
            ..LoopConfig::default()
        },
    );
    let report = runner
        .run_turn(
            TurnRequest {
                identity: identity.clone(),
                submission_id,
                receipt,
                payload_digest: pet_kernel::canonical::payload_digest(&payload).unwrap(),
                intent_kind: pet_kernel::IntentKind::UserMessage,
                source_kind: None,
                host_system: None,
                content: content.to_owned(),
                verification: None,
                attachments: Vec::new(),
            },
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(pet_loop::NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::clone(&steering) as Arc<dyn SteeringQueue>,
            },
        )
        .await
        .unwrap();
    let events = store.read_all_events(SESSION, BRANCH).unwrap();
    CheckpointRun {
        root,
        store,
        steering,
        provider,
        report,
        events,
    }
}

/// The Focus convergence reminder at 45 writes asks the checkpoint once.
/// Its `continue` next step is steering: the next loop drains that steering first and the
/// queued request is not taken or sent a second time.
#[tokio::test(flavor = "multi_thread")]
async fn focus_convergence_continues_once_then_drains_next_step() {
    let run = run_checkpoint_script(
        "narrowing-third",
        true,
        ProgressLimits::default(),
        |dir| {
            let path = dir.join("grind.js");
            let mut work: Vec<ProviderOutcome> = (0..45)
                .map(|index| {
                    tool_turn(call(
                        "fs.write",
                        json!({
                            "path": display_path(&path),
                            "content": format!("v{index}"),
                        }),
                    ))
                })
                .collect();
            work.push(text_turn("finished after the narrowing checkpoint"));
            work
        },
        vec![
            r#"{"status":"continue","reason":"the same path keeps being rewritten","next_step":"summarize the finished report"}"#,
        ],
        vec![r#"{"status":"done","reason":"complete"}"#],
        None,
    )
    .await;
    let requests = run.provider.requests();
    let checkpoints = progress_checkpoint_requests(&requests);
    assert_eq!(
        checkpoints.len(),
        1,
        "the third high-risk reminder takes and sends the checkpoint request exactly once"
    );
    let trigger = checkpoint_trigger(checkpoints[0]).expect("checkpoint trigger");
    assert!(
        trigger.contains("Attention narrowing") && trigger.contains("45 times"),
        "the trigger is the Focus convergence reminder: {trigger}"
    );
    assert!(
        request_text(checkpoints[0]).contains("Attention narrowing")
            && request_text(checkpoints[0]).contains("45 times"),
        "the high-risk warning note reached the checkpoint context"
    );
    assert_eq!(
        progress_warning_note_count(&run.events),
        1,
        "ordinary 5/15 rungs are quiet; only the convergence note is injected"
    );
    let checkpoint_index = requests
        .iter()
        .position(|request| std::ptr::eq(request, checkpoints[0]))
        .expect("checkpoint index");
    let after = requests[checkpoint_index + 1..]
        .iter()
        .find(|request| !is_checkpoint_request(request))
        .expect("a work request after the checkpoint");
    let after_text = request_text(after);
    assert!(
        after_text.contains("Stop checkpoint:")
            && after_text.contains("Next step: summarize the finished report"),
        "the next work request carries the drained next_step steering: {after_text}"
    );
    assert!(
        run.steering.is_empty(),
        "the next_step steering was drained before the next request"
    );
    assert_eq!(run.report.answer, "finished after the narrowing checkpoint");
    assert_eq!(
        run.report.terminal_state,
        TerminalState::DeliveredUnverified
    );
    run.cleanup();
}

/// The checkpoint runs with `with_images=false` even when the main model has already
/// received real image parts. Its instruction must say so and forbid reading that
/// projection fact as failed delivery or unseen screenshots, without re-adding images.
#[tokio::test(flavor = "multi_thread")]
async fn blind_checkpoint_discloses_omitted_images_without_requesting_them() {
    const PNG: &[u8] = &[
        0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44,
        0x52, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F,
        0x15, 0xC4, 0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00,
        0x01, 0x00, 0x00, 0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49,
        0x45, 0x4E, 0x44, 0xAE, 0x42, 0x60, 0x82,
    ];
    let run = run_checkpoint_script_with_image_input(
        "blind-image-disclosure",
        true,
        ProgressLimits {
            repeat_warning_thresholds: vec![3],
            ..ProgressLimits::default()
        },
        |dir| {
            let image = dir.join("shot.png");
            std::fs::write(&image, PNG).unwrap();
            let mut work: Vec<ProviderOutcome> = (0..4)
                .map(|_| {
                    tool_turn(call(
                        "fs.read",
                        json!({"path": display_path(&image)}),
                    ))
                })
                .collect();
            work.push(text_turn("finished after reviewing screenshots"));
            work
        },
        vec![
            r#"{"status":"continue","reason":"use the main model's conclusions","next_step":"finish the report from the text evidence"}"#,
        ],
        vec![r#"{"status":"done","reason":"complete"}"#],
        (None, CapabilityState::Supported),
    )
    .await;
    let requests = run.provider.requests();
    let checkpoints = progress_checkpoint_requests(&requests);
    assert_eq!(checkpoints.len(), 1, "one progress checkpoint is sent");
    let checkpoint = checkpoints[0];
    let checkpoint_images: usize = checkpoint.messages.iter().map(|m| m.images.len()).sum();
    assert_eq!(
        checkpoint_images, 0,
        "the checkpoint must still strip all image parts"
    );
    let checkpoint_index = requests
        .iter()
        .position(|request| std::ptr::eq(request, checkpoint))
        .expect("checkpoint index");
    let main_images_before: usize = requests[..checkpoint_index]
        .iter()
        .filter(|request| !is_checkpoint_request(request))
        .flat_map(|request| &request.messages)
        .map(|message| message.images.len())
        .sum();
    assert!(
        main_images_before > 0,
        "the main model really received the screenshot parts before the blind checkpoint"
    );
    let text = request_text(checkpoint);
    assert!(
        text.contains("Images are omitted from this checkpoint context by design"),
        "checkpoint instruction must disclose that images are omitted: {text}"
    );
    assert!(
        text.contains("never evidence that an image failed to send, was not delivered, or was not seen by the main model"),
        "checkpoint instruction must forbid treating omission as transport failure or unseen images: {text}"
    );
    assert!(
        text.contains("Any \"image not sent\" or \"not sent\" note in these messages describes only that omission here"),
        "checkpoint instruction must disambiguate the placeholder notes already in its context: {text}"
    );
    assert_eq!(run.report.answer, "finished after reviewing screenshots");
    run.cleanup();
}

/// A checkpoint `continue` that already queued its next step must not restore the warning
/// request: once that steering is drained the request is not hung again.
#[tokio::test(flavor = "multi_thread")]
async fn a_queued_checkpoint_next_step_does_not_rehang_the_request() {
    let run = run_checkpoint_script(
        "queued-next-step",
        true,
        ProgressLimits {
            repeat_warning_thresholds: vec![3],
            ..ProgressLimits::default()
        },
        |dir| {
            let input = dir.join("input.txt");
            std::fs::write(&input, "unchanged input\n").unwrap();
            let mut work: Vec<ProviderOutcome> = (0..4)
                .map(|_| {
                    tool_turn(call(
                        "fs.read",
                        json!({"path": display_path(&input)}),
                    ))
                })
                .collect();
            work.push(text_turn("finished after the repeated-call checkpoint"));
            work
        },
        vec![
            r#"{"status":"continue","reason":"the same read keeps returning","next_step":"switch from rereading to writing the answer"}"#,
        ],
        vec![r#"{"status":"done","reason":"complete"}"#],
        None,
    )
    .await;
    let requests = run.provider.requests();
    let checkpoints = progress_checkpoint_requests(&requests);
    assert_eq!(
        checkpoints.len(),
        1,
        "a queued next_step must not rehang the request for another checkpoint"
    );
    let trigger = checkpoint_trigger(checkpoints[0]).expect("checkpoint trigger");
    assert!(
        trigger.contains("progress warning at the final configured threshold")
            && trigger.contains("Repeated tool call warning"),
        "the final repeat warning triggered the checkpoint: {trigger}"
    );
    let checkpoint_index = requests
        .iter()
        .position(|request| std::ptr::eq(request, checkpoints[0]))
        .expect("checkpoint index");
    let after = requests[checkpoint_index + 1..]
        .iter()
        .find(|request| !is_checkpoint_request(request))
        .expect("a work request after the checkpoint");
    let after_text = request_text(after);
    assert!(
        after_text.contains("Stop checkpoint:")
            && after_text.contains("Next step: switch from rereading to writing the answer"),
        "the queued next_step reached the next work request: {after_text}"
    );
    assert!(
        run.steering.is_empty(),
        "the checkpoint's queued steering was drained"
    );
    assert_eq!(
        run.report.answer,
        "finished after the repeated-call checkpoint"
    );
    assert_eq!(
        run.report.terminal_state,
        TerminalState::DeliveredUnverified
    );
    run.cleanup();
}

/// When the checkpoint returns `continue` without queueing a next step (another machine
/// steering input is already pending when its request returns), the warning request is
/// restored and the retry happens after that steering is drained.
#[tokio::test(flavor = "multi_thread")]
async fn a_checkpoint_continue_without_a_queued_next_step_restores_the_request() {
    let run = run_checkpoint_script(
        "restore-request",
        true,
        ProgressLimits {
            repeat_warning_thresholds: vec![3],
            ..ProgressLimits::default()
        },
        |dir| {
            let input = dir.join("input.txt");
            std::fs::write(&input, "unchanged input\n").unwrap();
            (0..4)
                .map(|_| {
                    tool_turn(call(
                        "fs.read",
                        json!({"path": display_path(&input)}),
                    ))
                })
                .collect()
        },
        vec![
            r#"{"status":"continue","reason":"the repeated read is not progress","next_step":"SHOULD_NOT_BE_QUEUED"}"#,
            r#"{"status":"done","reason":"converged after restoring the warning checkpoint"}"#,
        ],
        Vec::new(),
        Some((1, "MACHINE_CONCURRENT_NOTE")),
    )
    .await;
    let requests = run.provider.requests();
    let checkpoints = progress_checkpoint_requests(&requests);
    assert_eq!(
        checkpoints.len(),
        2,
        "a Continue that queued no next step restores the warning request for one retry"
    );
    assert!(
        !requests
            .iter()
            .any(|request| request_text(request).contains("SHOULD_NOT_BE_QUEUED")),
        "the ignored checkpoint decision did not queue its next step"
    );
    let second_text = request_text(checkpoints[1]);
    assert!(
        second_text.contains("MACHINE_CONCURRENT_NOTE"),
        "the pending steering was drained before the restored checkpoint request: {second_text}"
    );
    assert!(
        run.steering.is_empty(),
        "the concurrent machine steering was drained"
    );
    assert_eq!(
        run.report.answer,
        "converged after restoring the warning checkpoint"
    );
    assert_eq!(
        run.report.terminal_state,
        TerminalState::DeliveredUnverified
    );
    run.cleanup();
}

/// With checkpoints disabled the high-risk warning is still injected for the model, but its
/// checkpoint request is neither taken nor sent.
#[tokio::test(flavor = "multi_thread")]
async fn a_disallowed_checkpoint_does_not_take_the_high_risk_request() {
    let run = run_checkpoint_script(
        "checkpoint-disallowed",
        false,
        ProgressLimits {
            repeat_warning_thresholds: vec![3],
            ..ProgressLimits::default()
        },
        |dir| {
            let input = dir.join("input.txt");
            std::fs::write(&input, "unchanged input\n").unwrap();
            let mut work: Vec<ProviderOutcome> = (0..4)
                .map(|_| tool_turn(call("fs.read", json!({"path": display_path(&input)}))))
                .collect();
            work.push(text_turn("finished without a checkpoint"));
            work
        },
        vec![r#"{"status":"done","reason":"unexpected checkpoint"}"#],
        Vec::new(),
        None,
    )
    .await;
    let requests = run.provider.requests();
    assert!(
        progress_checkpoint_requests(&requests).is_empty(),
        "no checkpoint request is sent while checkpoints are disallowed"
    );
    assert!(
        requests
            .iter()
            .all(|request| !is_checkpoint_request(request)),
        "the disallowed checkpoint never reaches the provider"
    );
    assert_eq!(
        requests.len(),
        5,
        "four reads and the final answer, with no checkpoint request"
    );
    let last_text = request_text(requests.last().expect("final work request"));
    assert!(
        last_text.contains("Repeated tool call warning:")
            && last_text.contains("warning threshold 3"),
        "the high-risk warning still reached the model: {last_text}"
    );
    assert_eq!(run.report.answer, "finished without a checkpoint");
    assert_eq!(
        run.report.terminal_state,
        TerminalState::DeliveredUnverified
    );
    run.cleanup();
}

/// One attempt gets one reminder per `(tool, threshold)` trigger identity. A second loop on
/// the same tool with another argument set repeats an already-delivered rung; without user
/// steering it is not a new trigger and must not be pushed through by an ordinal suffix.
#[tokio::test(flavor = "multi_thread")]
async fn a_second_repeated_call_loop_on_another_argument_set_does_not_repeat_a_rung() {
    let notes = notes(false, |dir| {
        let first = dir.join("first.txt");
        let second = dir.join("second.txt");
        let breaker = dir.join("breaker.txt");
        for (path, text) in [
            (&first, "first"),
            (&second, "second"),
            (&breaker, "breaker"),
        ] {
            std::fs::write(path, text).unwrap();
        }
        let read = |path: &Path| call("fs.read", json!({"path": display_path(path)}));
        let mut calls = vec![read(&first); 6];
        calls.push(read(&breaker));
        calls.extend(vec![read(&second); 6]);
        calls
    })
    .await;
    let warnings: Vec<&String> = notes
        .iter()
        .map(|(_, note)| note)
        .filter(|note| note.starts_with("Repeated tool call warning:"))
        .collect();
    assert_eq!(
        warnings.len(),
        2,
        "only thresholds 3 and 5 are new trigger identities: {notes:?}"
    );
    assert!(warnings[0].contains("threshold 3") && warnings[1].contains("threshold 5"));
    for warning in &warnings {
        assert!(warning.contains("fs.read"), "{warning}");
        assert!(
            !warning.contains("This is repeated-call reminder"),
            "{warning}"
        );
    }
}

/// Two argument sets crossing the same cumulative threshold at different counts must not be
/// charged the threshold count per set: the aggregate reports the real total and range.
#[tokio::test(flavor = "multi_thread")]
async fn cumulative_reminder_reports_real_totals_for_unequal_argument_sets() {
    let notes = notes(false, |dir| {
        let a = dir.join("a.txt");
        let b = dir.join("b.txt");
        std::fs::write(&a, "a").unwrap();
        std::fs::write(&b, "b").unwrap();
        let read = |path: &Path| call("fs.read", json!({"path": display_path(path)}));
        let mut calls = Vec::new();
        let filler = |index: usize| {
            let path = dir.join(format!("filler-{index}.txt"));
            std::fs::write(&path, "filler").unwrap();
            read(&path)
        };
        for index in 0..10 {
            calls.push(read(&a));
            calls.push(filler(index));
        }
        for index in 10..15 {
            calls.push(read(&b));
            calls.push(filler(index));
        }
        calls
    })
    .await;
    let reminders: Vec<&String> = notes
        .iter()
        .map(|(_, note)| note)
        .filter(|note| note.starts_with("Repeated call reminder:"))
        .collect();
    assert_eq!(reminders.len(), 3, "{notes:?}");
    let aggregate = reminders[2];
    assert!(
        aggregate.contains("15 times across 2 argument sets")
            && aggregate.contains("between 5 and 10 times per argument set"),
        "the aggregate names the real fifteen calls across ten and five: {aggregate}"
    );
    assert!(
        !aggregate.contains("10 times across 2 argument sets"),
        "the threshold count must not be charged to every set: {aggregate}"
    );
}

/// Recovering once and failing three times again repeats the `(class, tool, threshold 3)`
/// trigger identity within the same user attempt. No ordinal suffix may turn that into a
/// second note.
#[tokio::test(flavor = "multi_thread")]
async fn a_later_failure_streak_without_steering_does_not_repeat_a_rung() {
    let notes = notes(false, |dir| {
        let ok = dir.join("ok.txt");
        std::fs::write(&ok, "ok").unwrap();
        let missing = dir.join("missing.txt");
        let read_ok = call("fs.read", json!({"path": display_path(&ok)}));
        let read_missing = call("fs.read", json!({"path": display_path(&missing)}));
        let mut calls = vec![read_missing.clone(); 3];
        calls.push(read_ok);
        calls.extend(vec![read_missing; 3]);
        calls
    })
    .await;
    let warnings: Vec<&String> = notes
        .iter()
        .map(|(_, note)| note)
        .filter(|note| note.starts_with("Consecutive failure warning:"))
        .collect();
    assert_eq!(
        warnings.len(),
        1,
        "the threshold-3 failure trigger fired once in this attempt: {notes:?}"
    );
    assert!(
        !warnings[0].contains("This is failure reminder"),
        "{warnings:?}"
    );
}

/// S6's shape: four argument sets each reach their fifth cumulative call in one tool-call
/// batch. They must reach the model as one aggregate note, not four incremental notes all
/// delivered before the very same model request.
#[tokio::test(flavor = "multi_thread")]
async fn simultaneous_cumulative_crossings_emit_one_aggregate_note() {
    let notes = notes_from_batches(|dir| {
        let reads: Vec<_> = (0..4)
            .map(|i| {
                let path = dir.join(format!("shot-{i}.png"));
                std::fs::write(&path, b"same bytes").unwrap();
                call("fs.read", json!({"path": display_path(&path)}))
            })
            .collect();
        (0..5).map(|_| reads.clone()).collect()
    })
    .await;
    let reminders: Vec<&String> = notes
        .iter()
        .map(|(_, note)| note)
        .filter(|note| note.starts_with("Repeated call reminder:"))
        .collect();
    assert_eq!(
        reminders.len(),
        1,
        "one flush produces one aggregate: {notes:?}"
    );
    assert!(
        reminders[0].contains("20 times across 4 argument sets")
            && reminders[0].contains("5 times per argument set"),
        "the aggregate names the real twenty calls across four sets: {}",
        reminders[0]
    );
}

/// Steering drops warnings queued before the correction, clears the old failure streak,
/// and reopens trigger identities for the new attempt. Three failures after the correction
/// warn once at threshold 3 — never at the old cumulative streak's 4/5/6.
#[tokio::test(flavor = "multi_thread")]
async fn user_steering_resets_failure_counts_and_drops_stale_warnings() {
    let (notes, text) = notes_with_steering(
        false,
        |dir| {
            let missing = dir.join("missing.txt");
            vec![call("fs.read", json!({"path": display_path(&missing)})); 6]
        },
        Some((3, "stop retrying the old path and check fresh failures")),
    )
    .await;
    assert!(text.is_some());
    let warnings: Vec<(usize, &String)> = notes
        .iter()
        .filter(|(_, note)| note.starts_with("Consecutive failure warning:"))
        .map(|(results, note)| (*results, note))
        .collect();
    assert_eq!(warnings.len(), 1, "{notes:?}");
    assert!(
        warnings[0].0 >= 6,
        "only the post-steering streak warns: {warnings:?}"
    );
    assert!(warnings[0].1.contains("failed 3 times"), "{warnings:?}");
}

/// A high-risk rung whose reminder identity was already injected must not send a checkpoint
/// either: the checkpoint request belongs to an admitted warning, not to an ordinal variant.
#[tokio::test(flavor = "multi_thread")]
async fn a_deduplicated_high_risk_warning_does_not_request_a_checkpoint() {
    let run = run_checkpoint_script(
        "dedup-high-risk",
        true,
        ProgressLimits {
            repeat_warning_thresholds: vec![3],
            ..ProgressLimits::default()
        },
        |dir| {
            let first = dir.join("first.txt");
            let second = dir.join("second.txt");
            let breaker_path = dir.join("breaker.txt");
            std::fs::write(&first, "first\n").unwrap();
            std::fs::write(&second, "second\n").unwrap();
            std::fs::write(&breaker_path, "breaker\n").unwrap();
            let a = call("fs.read", json!({"path": display_path(&first)}));
            let breaker = call("fs.read", json!({"path": display_path(&breaker_path)}));
            let b = call("fs.read", json!({"path": display_path(&second)}));
            let mut work: Vec<ProviderOutcome> = vec![a.clone(); 5]
                .into_iter()
                .chain([breaker])
                .chain(vec![b.clone(); 5])
                .map(tool_turn)
                .collect();
            work.push(text_turn("finished without a second identical warning"));
            work
        },
        vec![r#"{"status":"continue","reason":"switch approach","next_step":"inspect the other input"}"#],
        vec![r#"{"status":"done","reason":"complete"}"#],
        None,
    )
    .await;
    let requests = run.provider.requests();
    assert_eq!(
        progress_checkpoint_requests(&requests).len(),
        1,
        "only the first admitted threshold-3 warning may ask for a checkpoint: {requests:?}"
    );
    let repeat_notes = run
        .events
        .iter()
        .filter(|event| {
            event.category == Category::UserIntent
                && event.payload["submissionId"]
                    .as_str()
                    .is_some_and(|id| id.contains("-progress-warning-"))
        })
        .map(|event| {
            let digest = event.payload["contentRef"]["digest"].as_str().unwrap();
            String::from_utf8(run.store.get_blob(digest).unwrap()).unwrap()
        })
        .filter(|text| text.starts_with("Repeated tool call warning:"))
        .count();
    assert_eq!(repeat_notes, 1, "{repeat_notes}");
    run.cleanup();
}
