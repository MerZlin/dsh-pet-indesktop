//! W69-F1: a rubric a person writes gets a content address, and the criteria that pin
//! one stay pinned.
//!
//! W61 gave three kinds of criterion a product entry (`check` / `artifact` / `rubric`),
//! but the rubric row asked for `rubricRef` — a digest of bytes that had to exist in the
//! store already — and the product had no way to write bytes (`ipc/1` offers `blob.read`
//! and nothing else). So "set up a scoring rule from nothing" could not be finished.
//! These cases are the write path: `goal.create` accepts the rubric **text**, the server
//! lands it, and the criterion it stores names the address it landed at.
//!
//! Four things are pinned here and none of them is allowed to drift:
//!
//! * **the address is the bytes**, hashed the same way `service.rs` hashes them when it
//!   judges (`sha256_digest(&rubric)` vs `rubricSha`), and the same text twice is the same
//!   address (landing is content-addressed, so a repeat is not a second copy);
//! * **each refusal is its own word** — blank, oversized, unprintable, both-shapes, and
//!   an identity that is not this host's — because "the rubric was refused" leaves a
//!   person with nothing to fix;
//! * **a refusal writes nothing**: the bytes are refused *before* they are landed;
//! * **the judge is still the host's** — a stored rubric on a host that registered no
//!   judge still records `judge_unavailable` at judgement time. Nothing here invents a
//!   built-in judge.

use pet_harness::goals::{HarnessGoalPort, RUBRIC_TEXT_MAX_BYTES};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::Identity;
use pet_rpc::GoalPort;
use serde_json::{json, Value};

// The `reason` codes below are written as literals on purpose: they are the wire contract a
// client switches on, so a rename in the enum has to break these cases rather than follow
// them silently.

fn setup(label: &str) -> (std::path::PathBuf, pet_store::Store) {
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "w69-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:w69",
        "instance:w69",
        1,
    ))
    .unwrap();
    (root, store)
}

fn host_identity() -> Identity {
    Identity::new(
        "profile:w69",
        "instance:w69",
        1,
        "backend:w69",
        "session:w69",
        "branch:w69",
    )
}

fn rubric(text: &str) -> Value {
    json!({"mode":"all","criteria":[{
        "id":"rubric:acceptance",
        "statement":"独立评分规则判过这份规则",
        "required":true,
        "kind":"rubric",
        "evidence":{"judgeRef":"judge:independent","rubricText":text},
        "independence":"machine"
    }]})
}

fn create_with(
    port: &HarnessGoalPort,
    objective: &str,
    acceptance: Value,
    identity: Option<&Identity>,
) -> Value {
    let mut params = json!({
        "objective": objective,
        "acceptance": acceptance,
        "confirmedBy": "user_clicked_continue_until_done",
        "mutationId": format!("create:{objective}"),
    });
    if let Some(identity) = identity {
        params["identity"] = identity.to_value();
    }
    port.create(&params).unwrap()
}

fn evidence_of(card: &Value) -> &Value {
    &card["acceptance"]["criteria"][0]["evidence"]
}

#[test]
fn a_rubric_written_from_nothing_lands_at_its_own_address() {
    let (_root, store) = setup("from-zero");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let text = "1. 报告里有结论\n2. 结论引用了实测数字\n";
    let card = create_with(&port, "把报告写完", rubric(text), Some(&host_identity()));
    assert_eq!(card["accepted"], true, "{card}");
    let evidence = evidence_of(&card);
    let reference = evidence["rubricRef"].as_str().expect("rubricRef");
    assert_eq!(
        evidence["rubricSha"].as_str(),
        Some(reference),
        "内容寻址：ref 的摘要就是字节摘要，两个值必然同一个 —— {evidence}"
    );
    assert!(
        evidence.get("rubricText").is_none(),
        "落成 blob 之后证据里不该还留一份文本副本：{evidence}"
    );
    let landed = store.get_blob(reference).expect("rubric bytes");
    assert_eq!(landed, text.as_bytes());
    assert_eq!(
        sha256_digest(&landed),
        reference,
        "service.rs:378 比的就是这个摘要： rubricSha 必须等于 rubric 字节的 sha256"
    );
}

#[test]
fn the_same_rubric_text_twice_is_the_same_address() {
    let (_root, store) = setup("idempotent");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let text = "报告必须写出复现命令。";
    let first = create_with(&port, "目标一", rubric(text), Some(&host_identity()));
    let second = create_with(&port, "目标二", rubric(text), Some(&host_identity()));
    assert_eq!(first["accepted"], true, "{first}");
    assert_eq!(second["accepted"], true, "{second}");
    assert_eq!(
        evidence_of(&first)["rubricRef"],
        evidence_of(&second)["rubricRef"],
        "同一份文本重复提交必须是同一个 ref（幂等），否则两条目标会钉住两份相同的字节"
    );
}

#[test]
fn a_blank_rubric_is_refused_by_name() {
    let (_root, store) = setup("blank");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let card = create_with(&port, "留空", rubric("   \n\t "), Some(&host_identity()));
    assert_eq!(card["accepted"], false, "{card}");
    assert_eq!(
        card["reason"], "rubric_text_empty",
        "\"空的规则\"与\"没有规则\"是两件事：{card}"
    );
    assert!(card["detail"].as_str().is_some_and(|text| !text.is_empty()));
}

#[test]
fn an_oversized_rubric_is_refused_with_the_limit_and_lands_nothing() {
    let (_root, store) = setup("too-large");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let text = "x".repeat(RUBRIC_TEXT_MAX_BYTES + 1);
    let card = create_with(&port, "太长", rubric(&text), Some(&host_identity()));
    assert_eq!(card["accepted"], false, "{card}");
    assert_eq!(card["reason"], "rubric_text_too_large");
    let detail = card["detail"].as_str().expect("detail");
    assert!(
        detail.contains(&RUBRIC_TEXT_MAX_BYTES.to_string()),
        "拒绝要说上限是多少，否则用户只能猜：{detail}"
    );
    assert!(
        store.get_blob(&sha256_digest(text.as_bytes())).is_err(),
        "拒绝发生在落盘之前：超限的字节不许进 store"
    );
}

#[test]
fn a_rubric_with_control_characters_is_refused_by_name() {
    let (_root, store) = setup("unprintable");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let card = create_with(
        &port,
        "乱码",
        rubric("正常\u{0}正文"),
        Some(&host_identity()),
    );
    assert_eq!(card["accepted"], false, "{card}");
    assert_eq!(card["reason"], "rubric_text_not_printable");
    assert!(
        card["detail"]
            .as_str()
            .is_some_and(|detail| detail.contains("U+0000")),
        "要点名是哪个字符：{card}"
    );
}

#[test]
fn a_rubric_that_is_both_text_and_a_reference_is_refused_as_ambiguous() {
    let (_root, store) = setup("conflict");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let landed = store.put_blob(b"pinned elsewhere").unwrap();
    let mut acceptance = rubric("另一份文本");
    acceptance["criteria"][0]["evidence"]["rubricRef"] = json!(landed.digest);
    acceptance["criteria"][0]["evidence"]["rubricSha"] = json!(landed.digest);
    let card = create_with(&port, "两个形状一起来", acceptance, Some(&host_identity()));
    assert_eq!(card["accepted"], false, "{card}");
    assert_eq!(
        card["reason"], "rubric_text_conflicts_with_reference",
        "两种形状同时出现时不能悄悄选一个：{card}"
    );
}

#[test]
fn a_rubric_written_without_an_identity_is_refused_by_name() {
    let (_root, store) = setup("no-identity");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let card = create_with(&port, "没身份", rubric("报告要有结论"), None);
    assert_eq!(card["accepted"], false, "{card}");
    assert_eq!(card["reason"], "rubric_identity_required");
    assert!(
        store
            .get_blob(&sha256_digest("报告要有结论".as_bytes()))
            .is_err(),
        "没身份就一个字节都不落"
    );
}

#[test]
fn a_rubric_offered_by_another_host_is_refused_and_lands_nothing() {
    let (_root, store) = setup("other-host");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let text = "报告要有结论";
    // Two ways to be somebody else: another profile, and this profile's *previous*
    // instance (a stale epoch is a different host that happens to share a name).
    for (label, identity) in [
        (
            "另一个 profile",
            Identity::new(
                "profile:other",
                "instance:w69",
                1,
                "backend:w69",
                "session:w69",
                "branch:w69",
            ),
        ),
        (
            "过期代次",
            Identity::new(
                "profile:w69",
                "instance:w69",
                2,
                "backend:w69",
                "session:w69",
                "branch:w69",
            ),
        ),
    ] {
        let mut acceptance = rubric(text);
        acceptance["criteria"][0]["id"] = json!(format!("rubric:{label}"));
        let card = create_with(&port, label, acceptance, Some(&identity));
        assert_eq!(card["accepted"], false, "{label}: {card}");
        assert_eq!(
            card["reason"], "rubric_identity_mismatch",
            "身份不符要单独一个词（{label}）：{card}"
        );
    }
    assert!(
        store.get_blob(&sha256_digest(text.as_bytes())).is_err(),
        "身份不符时一个字节都不许落"
    );
}

#[test]
fn a_rubric_offered_by_this_host_with_a_turn_is_accepted() {
    // A turn present is allowed, not required: a rubric is written while the goal is
    // being created, which is outside any turn (unlike a manual attestation, which binds
    // a person's word to the attempt that was judged).
    let (_root, store) = setup("with-turn");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let card = create_with(
        &port,
        "带回合",
        rubric("报告要有结论"),
        Some(&host_identity().with_turn("turn:w69")),
    );
    assert_eq!(card["accepted"], true, "{card}");
}

#[test]
fn a_rubric_that_pins_an_existing_reference_still_needs_no_identity() {
    let (_root, store) = setup("pinned-ref");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let landed = store.put_blob(b"require report").unwrap();
    let acceptance = json!({"mode":"all","criteria":[{
        "id":"rubric:acceptance",
        "statement":"独立评分规则判过",
        "required":true,
        "kind":"rubric",
        "evidence":{"judgeRef":"judge:independent","rubricRef":landed.digest,"rubricSha":landed.digest},
        "independence":"machine"
    }]});
    let card = create_with(&port, "老客户端", acceptance, None);
    assert_eq!(
        card["accepted"], true,
        "只钉已存在的 ref 的旧客户端不受影响，也不必补身份：{card}"
    );
}

#[test]
fn editing_acceptance_takes_the_same_write_path() {
    // `goal.update` is the other way a rubric reaches a goal. If it only took the
    // reference shape, a rule could be written once and then never changed without
    // deleting the goal — so the same materialisation runs there.
    let (_root, store) = setup("update");
    let port = HarnessGoalPort::new(store.clone(), "workspace:w69", "config:w69");
    let landed = store.put_blob(b"the old rule").unwrap();
    let acceptance = json!({"mode":"all","criteria":[{
        "id":"rubric:acceptance",
        "statement":"独立评分规则判过",
        "required":true,
        "kind":"rubric",
        "evidence":{"judgeRef":"judge:independent","rubricRef":landed.digest,"rubricSha":landed.digest},
        "independence":"machine"
    }]});
    let created = create_with(&port, "可改评分规则", acceptance, None);
    assert_eq!(created["accepted"], true, "{created}");
    let goal_id = created["goalId"].as_str().expect("goalId");
    let updated = port
        .update(&json!({
            "goalId": goal_id,
            "expectedRevision": 1,
            "acceptance": rubric("the new rule"),
            "mutationId": "update:rubric-text",
            "identity": host_identity().to_value(),
        }))
        .unwrap();
    assert_eq!(updated["accepted"], true, "{updated}");
    let evidence = evidence_of(&updated);
    let reference = evidence["rubricRef"].as_str().expect("rubricRef");
    assert_eq!(
        store.get_blob(reference).unwrap(),
        b"the new rule",
        "改过的那一份真的落到了它的地址上"
    );
    assert_eq!(evidence["rubricSha"].as_str(), Some(reference));
    assert_eq!(updated["revision"], 2);
}

#[tokio::test]
async fn a_written_rubric_is_still_judged_by_the_hosts_judge_and_nowhere_else() {
    // No judge registered in this store: the engine must say so at judgement time rather
    // than pretend the rubric was scored. This is W61's promise, re-checked on the new
    // write path — nothing here invents a built-in judge.
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "w69-judge-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.workspace_id = "workspace:w69".into();
    config.interactive = true;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.mode = pet_kernel::PermissionMode::Interactive;
    let harness: Harness = Harness::open(config).unwrap();
    let port = HarnessGoalPort::new(
        harness.store().clone(),
        harness.config().workspace_id.clone(),
        format!("config:{}", harness.config().workspace_id),
    )
    .with_harness(harness.clone());
    let identity = Identity::new(
        &harness.config().profile_id,
        &harness.config().instance_id,
        harness.config().instance_epoch,
        &harness.config().backend_id,
        "session:w69-judge",
        "branch:w69-judge",
    );
    let card = create_with(&port, "把报告写完", rubric("报告要有结论"), Some(&identity));
    assert_eq!(card["accepted"], true, "{card}");
    let goal_id = card["goalId"].as_str().expect("goalId").to_string();
    let stored = pet_harness::goals::GoalService::new(harness.store().clone())
        .read(&goal_id)
        .unwrap()
        .expect("stored goal")
        .1;
    assert!(
        !stored.evidence.iter().any(|item| item.passed),
        "还没判之前不许有任何通过的证据"
    );
    let result = harness
        .run_goal(
            &goal_id,
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    let detail: Value = serde_json::from_slice(
        &harness
            .store()
            .get_blob(&result.evidence[0].evidence_ref)
            .unwrap(),
    )
    .unwrap();
    assert_eq!(
        detail["status"], "judge_unavailable",
        "没注册 judge 就必须如实说判不了，不许给一个假结论：{detail}"
    );
}
