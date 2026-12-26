//! 鱼群角色目录的封闭 schema（F1 Task 1）。
//!
//! 设计权威：`D:/dsh-pet-4.5/docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md`
//! §4.1（角色目录）、§4.2（模型价格与实测记录）、§13.1（历史存快照，本任务只保证文档能
//! 存住这些字段）。计划：`docs/plans/FISH-SCHOOL-F1-ROLE-CONFIG-2026-11-22.md` Task 1。
//!
//! 这里钉的是**配置文档**的合同，不是 UI、不是 provider，也不启动任何模型：
//!
//! 1. 五类角色（四内置 + 自定义）与 `fishSchool.enabled` 能存能读回；
//! 2. 角色的 `modelRef` 复用既有引用校验（指向不存在的连接/模型必须拒）；
//! 3. 模型的 `pricing` 与 `evaluation` 是**可选、封闭**的只读形状：未知价格不写就是
//!    unknown（绝不落成 0），实测记录必须带任务、尝试数与证据引用；
//! 4. 主脑角色的模型引用不许成为第二份主模型真值（`assistantModelRef` 是唯一真值）；
//! 5. 任何非法输入都在**写入之前**被拒——被拒之后文档与 revision 一个字节都没动；
//! 6. 旧文档（一个鱼群字段都没有）逐字兼容：能校验、能存、读回不变。

use std::path::{Path, PathBuf};

use pet_harness::config_service::{
    ConfigError, ConfigService, LiveState, PatchReply, PatchRequest, ValidationError,
};
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

// ---------------------------------------------------------------- 夹具

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-fish-school-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn service(root: &Path) -> ConfigService {
    let store = Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens");
    ConfigService::new(store)
}

/// 一份最小的旧文档：两个连接、三个模型，**没有任何鱼群字段**。
fn legacy_document() -> Value {
    json!({
        "connections": [
            {
                "connectionId": "conn:main",
                "label": "主脑连接",
                "protocol": "openai_chat",
                "baseUrl": "https://main.example.invalid/v1",
                "credentialRef": "provider/main",
                "models": [{
                    "id": "main-model",
                    "facts": {
                        "contextWindow": {"value": 131072, "source": "user"},
                        "toolCalling": {"state": "unknown", "source": "absent"},
                        "imageInput": {"state": "unknown", "source": "absent"},
                        "streaming": {"state": "unknown", "source": "absent"},
                        "thinking": {"state": "unknown", "source": "absent"}
                    }
                }]
            },
            {
                "connectionId": "conn:work",
                "label": "力工连接",
                "protocol": "anthropic_messages",
                "baseUrl": "https://work.example.invalid/v1",
                "credentialRef": "provider/work",
                "models": [
                    {"id": "work-model", "facts": {}},
                    {"id": "review-model", "facts": {}}
                ]
            }
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model"},
        "sessionModelRefs": {}
    })
}

fn main_ref() -> Value {
    json!({"connectionId": "conn:main", "modelId": "main-model"})
}

fn role(role_id: &str, name: &str, kind: &str, model_ref: Value) -> Value {
    json!({
        "roleId": role_id,
        "name": name,
        "kind": kind,
        "modelRef": model_ref,
        "enabled": true,
        "instructions": ""
    })
}

/// 四内置角色 + 一个自定义角色。主脑的引用与 `assistantModelRef` 一致（唯一真值）。
fn five_roles() -> Value {
    json!([
        role("coordinator", "主脑肥鱼", "coordinator", main_ref()),
        role(
            "executor",
            "力工肥鱼",
            "executor",
            json!({"connectionId": "conn:work", "modelId": "work-model"})
        ),
        role(
            "planner",
            "策划肥鱼",
            "planner",
            json!({"connectionId": "conn:work", "modelId": "work-model"})
        ),
        role(
            "reviewer",
            "审核肥鱼",
            "reviewer",
            json!({"connectionId": "conn:work", "modelId": "review-model"})
        ),
        role("custom:chinese", "中文润色", "custom", Value::Null)
    ])
}

fn document_with(fish: Value) -> Value {
    let mut document = legacy_document();
    document["fishSchool"] = fish;
    document
}

fn fish_school(enabled: bool, roles: Value) -> Value {
    json!({"enabled": enabled, "roles": roles})
}

fn errors(service: &ConfigService, document: &Value) -> Vec<ValidationError> {
    service.validate(ConfigService::CONNECTIONS, document)
}

fn codes(found: &[ValidationError]) -> Vec<String> {
    let mut codes: Vec<String> = found.iter().map(|item| item.code.clone()).collect();
    codes.sort();
    codes.dedup();
    codes
}

/// 一次保存：先把整份文档 `config.get` 一次拿到 revision，再按真实 CAS 存。
///
/// 返回 `Result`：被校验拒掉的保存是本套件要证的事之一，不能在这里 `expect`。
fn try_save(
    service: &ConfigService,
    document: Value,
    mutation: &str,
) -> Result<PatchReply, ConfigError> {
    let current = service
        .get(ConfigService::CONNECTIONS)
        .expect("read current")
        .map(|row| row.revision);
    service.patch(
        PatchRequest {
            namespace: ConfigService::CONNECTIONS.to_string(),
            expected_revision: current,
            patch: document,
            mutation_id: mutation.to_string(),
        },
        &LiveState::idle(),
    )
}

fn save(service: &ConfigService, document: Value, mutation: &str) -> PatchReply {
    try_save(service, document, mutation).expect("patch runs")
}

fn stored(service: &ConfigService) -> Value {
    service
        .get(ConfigService::CONNECTIONS)
        .expect("read")
        .expect("document exists")
        .document
}

// ---------------------------------------------------------------- 1. 存与读回

#[test]
fn four_builtin_roles_and_a_custom_role_survive_a_save_and_a_read_back() {
    let root = temp_root("roles");
    let service = service(&root);
    let document = document_with(fish_school(true, five_roles()));
    assert_eq!(errors(&service, &document), Vec::new(), "合法目录不该有错");
    let PatchReply::Committed(committed) = save(&service, document.clone(), "mutation:fish-1")
    else {
        panic!("a valid role directory must commit");
    };
    assert_eq!(committed.revision, 1);
    let read_back = stored(&service);
    assert_eq!(read_back["fishSchool"]["enabled"], json!(true));
    let roles = read_back["fishSchool"]["roles"]
        .as_array()
        .expect("roles array");
    assert_eq!(roles.len(), 5);
    let ids: Vec<&str> = roles
        .iter()
        .map(|item| item["roleId"].as_str().expect("roleId"))
        .collect();
    assert_eq!(
        ids,
        vec![
            "coordinator",
            "executor",
            "planner",
            "reviewer",
            "custom:chinese"
        ]
    );
    let kinds: Vec<&str> = roles
        .iter()
        .map(|item| item["kind"].as_str().expect("kind"))
        .collect();
    assert_eq!(
        kinds,
        vec!["coordinator", "executor", "planner", "reviewer", "custom"]
    );
    // 逐字段原样读回：名称、停用位、instructions 与引用都不许被改写
    assert_eq!(roles[1]["name"], json!("力工肥鱼"));
    assert_eq!(roles[1]["enabled"], json!(true));
    assert_eq!(roles[1]["instructions"], json!(""));
    assert_eq!(roles[1]["modelRef"]["connectionId"], json!("conn:work"));
    // 未配置模型的自定义角色：`null` 就是"还不知道用哪个"，不是编一个默认模型
    assert_eq!(roles[4]["modelRef"], Value::Null);
}

#[test]
fn a_disabled_school_keeps_its_roles_and_the_switch_is_one_boolean() {
    let root = temp_root("disabled");
    let service = service(&root);
    let document = document_with(fish_school(false, five_roles()));
    assert_eq!(errors(&service, &document), Vec::new());
    let _ = save(&service, document, "mutation:fish-off");
    let read_back = stored(&service);
    assert_eq!(read_back["fishSchool"]["enabled"], json!(false));
    assert_eq!(
        read_back["fishSchool"]["roles"]
            .as_array()
            .map(|roles| roles.len()),
        Some(5),
        "关掉开关不等于把角色目录删掉"
    );
}

// ---------------------------------------------------------------- 2. modelRef 复用既有校验

#[test]
fn a_role_model_ref_must_point_into_the_same_directory() {
    let root = temp_root("refs");
    let service = service(&root);
    let mut roles = five_roles();
    roles[1]["modelRef"] = json!({"connectionId": "conn:work", "modelId": "not-listed"});
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(
        codes(&found),
        vec!["unknown_model".to_string()],
        "{found:?}"
    );
    assert!(
        found[0].path.contains("fishSchool.roles[1].modelRef"),
        "错误要指到那一条角色上：{}",
        found[0].path
    );

    let mut roles = five_roles();
    roles[2]["modelRef"] = json!({"connectionId": "conn:elsewhere", "modelId": "work-model"});
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(
        codes(&found),
        vec!["unknown_connection".to_string()],
        "{found:?}"
    );

    // 引用形状本身不成立（缺 modelId）时，用与 assistantModelRef 同一条 `missing`
    let mut roles = five_roles();
    roles[3]["modelRef"] = json!({"connectionId": "conn:work"});
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(codes(&found), vec!["missing".to_string()], "{found:?}");
}

#[test]
fn a_role_may_restate_its_wire_but_not_a_different_one() {
    let root = temp_root("refs-protocol");
    let service = service(&root);

    // 设计 §4.1 的示例里 modelRef 带 `protocol`：与那条连接自己说的一致就可以
    let mut roles = five_roles();
    roles[1]["modelRef"] = json!({
        "connectionId": "conn:work",
        "modelId": "work-model",
        "protocol": "anthropic_messages"
    });
    assert_eq!(
        errors(&service, &document_with(fish_school(true, roles))),
        Vec::new()
    );

    // 与连接自己声明的协议不一致 = 文档里出现了两种线
    let mut roles = five_roles();
    roles[1]["modelRef"] = json!({
        "connectionId": "conn:work",
        "modelId": "work-model",
        "protocol": "openai_chat"
    });
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(
        codes(&found),
        vec!["protocol_mismatch".to_string()],
        "{found:?}"
    );
    assert!(
        found[0]
            .path
            .contains("fishSchool.roles[1].modelRef.protocol"),
        "{found:?}"
    );

    // 协议不是一个协议名时是类型错，不能被静默忽略（那等于文档里写着两种事实）
    let mut roles = five_roles();
    roles[1]["modelRef"] = json!({
        "connectionId": "conn:work",
        "modelId": "work-model",
        "protocol": {"name": "anthropic_messages"}
    });
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(codes(&found), vec!["type".to_string()], "{found:?}");

    // 这一版没有适配器的协议同样拒掉（角色不能用一条编不出来的线）
    let mut roles = five_roles();
    roles[1]["modelRef"] = json!({
        "connectionId": "conn:work",
        "modelId": "work-model",
        "protocol": "grpc_stream"
    });
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(codes(&found), vec!["unsupported".to_string()], "{found:?}");
}

// ---------------------------------------------------------------- 3. 价格与实测记录

/// `conn:work` 上的 `work-model` 加上这些字段（同连接上的 `review-model` 留着：
/// `five_roles()` 里审核角色指着它）。
fn model_with_extra(extra: Value) -> Value {
    let mut document = legacy_document();
    let mut model = json!({"id": "work-model", "facts": {}});
    if let Some(extra) = extra.as_object() {
        for (key, value) in extra {
            model[key] = value.clone();
        }
    }
    document["connections"][1]["models"] = json!([model, {"id": "review-model", "facts": {}}]);
    document
}

#[test]
fn a_model_may_state_its_prices_and_the_missing_ones_stay_unknown() {
    let root = temp_root("pricing");
    let service = service(&root);
    let document = model_with_extra(json!({
        "pricing": {
            "currency": "CNY",
            "inputPerMillion": 2.0,
            "outputPerMillion": 8.0,
            "source": "provider price page 2026-11-20",
            "effectiveAt": "2026-11-20"
        }
    }));
    assert_eq!(errors(&service, &document), Vec::new(), "合法价格不该有错");
    let mut full = document.clone();
    full["fishSchool"] = fish_school(true, five_roles());
    let _ = save(&service, full, "mutation:pricing");
    let model = stored(&service)["connections"][1]["models"][0].clone();
    let pricing = &model["pricing"];
    assert_eq!(pricing["currency"], json!("CNY"));
    assert_eq!(pricing["inputPerMillion"], json!(2.0));
    assert_eq!(pricing["outputPerMillion"], json!(8.0));
    // 没填的那一项**不存在**——它不能被补成 0（0 是"免费"，unknown 是"不知道"）
    assert!(
        pricing.get("cachedInputPerMillion").is_none(),
        "未填写的缓存价不许被补成 0：{pricing}"
    );
}

#[test]
fn an_explicitly_null_rate_is_unknown_not_an_error() {
    let root = temp_root("pricing-null");
    let service = service(&root);
    // `null` 与"没写这一项"是同一个意思：不知道。它不能被当成 0，也不该逼调用方写 0。
    let document = model_with_extra(json!({
        "pricing": {
            "currency": "CNY",
            "inputPerMillion": null,
            "outputPerMillion": 8.0,
            "source": "provider price page",
            "effectiveAt": "2026-11-20"
        }
    }));
    assert_eq!(errors(&service, &document), Vec::new());
    let _ = save(&service, document, "mutation:pricing-null");
    let pricing = stored(&service)["connections"][1]["models"][0]["pricing"].clone();
    assert_eq!(pricing["inputPerMillion"], Value::Null);
    assert_eq!(pricing["outputPerMillion"], json!(8.0));
}

#[test]
fn a_negative_or_meaningless_price_is_refused() {
    let root = temp_root("pricing-bad");
    let service = service(&root);
    let found = errors(
        &service,
        &model_with_extra(json!({
            "pricing": {
                "currency": "CNY",
                "inputPerMillion": -1.0,
                "source": "provider price page",
                "effectiveAt": "2026-11-20"
            }
        })),
    );
    assert_eq!(codes(&found), vec!["range".to_string()], "{found:?}");
    assert!(
        found[0].path.contains("pricing.inputPerMillion"),
        "{:?}",
        found[0].path
    );

    // 一块只有币种和来源、一个价格都没写的 `pricing` 什么也没说，不该被当成"已知"
    let found = errors(
        &service,
        &model_with_extra(json!({
            "pricing": {
                "currency": "CNY",
                "source": "provider price page",
                "effectiveAt": "2026-11-20"
            }
        })),
    );
    assert_eq!(codes(&found), vec!["missing".to_string()], "{found:?}");
}

fn evaluation(extra: Value) -> Value {
    let mut record = json!({
        "suite": "own:write-conflict",
        "version": "1",
        "scope": "两个任务改同一个文件时的冲突拒绝",
        "attempts": 12,
        "successes": 9,
        "tokens": 184320,
        "latencyMs": 8400,
        "cacheHits": 1200,
        "evidenceRefs": ["evidence/45/FISH-SCHOOL-EVAL-2026-11-22.md"],
        "measuredAt": "2026-11-22T06:30:00.000Z"
    });
    if let Some(extra) = extra.as_object() {
        for (key, value) in extra {
            record[key] = value.clone();
        }
    }
    record
}

#[test]
fn an_evaluation_record_needs_a_task_attempts_and_evidence() {
    let root = temp_root("evaluation");
    let service = service(&root);
    let document = model_with_extra(json!({"evaluation": [evaluation(json!({}))]}));
    assert_eq!(
        errors(&service, &document),
        Vec::new(),
        "合法实测记录不该有错"
    );
    let _ = save(&service, document, "mutation:eval");
    let model = stored(&service)["connections"][1]["models"][0].clone();
    let records = model["evaluation"].as_array().expect("evaluation array");
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["attempts"], json!(12));
    assert_eq!(records[0]["successes"], json!(9));
    assert_eq!(
        records[0]["evidenceRefs"],
        json!(["evidence/45/FISH-SCHOOL-EVAL-2026-11-22.md"])
    );
}

#[test]
fn an_evaluation_without_attempts_or_evidence_is_refused() {
    let root = temp_root("evaluation-bad");
    let service = service(&root);

    // 0 次尝试不是"一次成绩"，它什么也没测
    let found = errors(
        &service,
        &model_with_extra(json!({"evaluation": [evaluation(json!({"attempts": 0}))]})),
    );
    assert_eq!(codes(&found), vec!["range".to_string()], "{found:?}");

    // 成功数超过尝试数
    let found = errors(
        &service,
        &model_with_extra(json!(
            {"evaluation": [evaluation(json!({"attempts": 3, "successes": 4}))]}
        )),
    );
    assert_eq!(codes(&found), vec!["range".to_string()], "{found:?}");

    // 没有证据引用 = 一句无法核对的话
    let found = errors(
        &service,
        &model_with_extra(json!({"evaluation": [evaluation(json!({"evidenceRefs": []}))]})),
    );
    assert_eq!(codes(&found), vec!["missing".to_string()], "{found:?}");

    // 空字符串不算引用
    let found = errors(
        &service,
        &model_with_extra(json!({"evaluation": [evaluation(json!({"evidenceRefs": [""]}))]})),
    );
    assert_eq!(codes(&found), vec!["empty".to_string()], "{found:?}");

    // 任务 id 与测量时间都是这条记录的必备事实
    let found = errors(
        &service,
        &model_with_extra(json!({"evaluation": [evaluation(json!({"suite": " "}))]})),
    );
    assert_eq!(codes(&found), vec!["missing".to_string()], "{found:?}");
    let found = errors(
        &service,
        &model_with_extra(json!({"evaluation": [evaluation(json!({"measuredAt": ""}))]})),
    );
    assert_eq!(codes(&found), vec!["missing".to_string()], "{found:?}");
}

// ---------------------------------------------------------------- 4. 封闭 schema

#[test]
fn unknown_fields_inside_the_fish_school_shapes_are_refused() {
    let root = temp_root("closed");
    let service = service(&root);

    // fishSchool 自己
    let found = errors(
        &service,
        &document_with(json!({"enabled": true, "roles": [], "swarm": true})),
    );
    assert_eq!(
        codes(&found),
        vec!["unknown_field".to_string()],
        "{found:?}"
    );
    assert!(found[0].path.contains("fishSchool.swarm"), "{found:?}");

    // 一条角色
    let mut roles = five_roles();
    roles[0]["authorization"] = json!("host-auto");
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(
        codes(&found),
        vec!["unknown_field".to_string()],
        "{found:?}"
    );
    assert!(
        found[0].path.contains("fishSchool.roles[0].authorization"),
        "{found:?}"
    );

    // 价格块
    let found = errors(
        &service,
        &model_with_extra(json!({
            "pricing": {
                "currency": "CNY",
                "inputPerMillion": 2.0,
                "source": "provider price page",
                "effectiveAt": "2026-11-20",
                "guessed": true
            }
        })),
    );
    assert_eq!(
        codes(&found),
        vec!["unknown_field".to_string()],
        "{found:?}"
    );

    // 一条实测记录
    let found = errors(
        &service,
        &model_with_extra(json!(
            {"evaluation": [evaluation(json!({"score": 0.91}))]}
        )),
    );
    assert_eq!(
        codes(&found),
        vec!["unknown_field".to_string()],
        "{found:?}"
    );
}

#[test]
fn a_bad_role_id_or_a_duplicate_role_is_refused() {
    let root = temp_root("ids");
    let service = service(&root);

    for bad in ["", " ", "Executor", "力工", "with space", "-leading"] {
        let mut roles = five_roles();
        roles[1]["roleId"] = json!(bad);
        let found = errors(&service, &document_with(fish_school(true, roles)));
        assert!(
            !found.is_empty(),
            "roleId {bad:?} 应当被拒（它是主脑 spawn 时唯一的选人键）"
        );
        assert!(
            found
                .iter()
                .all(|item| item.path.contains("fishSchool.roles[1].roleId")),
            "错误要指到 roleId 上：{found:?}"
        );
    }

    let mut roles = five_roles();
    roles[4]["roleId"] = json!("executor");
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(codes(&found), vec!["duplicate".to_string()], "{found:?}");

    // 名字空着等于没有目录（用户看到的每一行都叫 ""）
    let mut roles = five_roles();
    roles[1]["name"] = json!("  ");
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(codes(&found), vec!["missing".to_string()], "{found:?}");
}

#[test]
fn a_role_kind_must_be_one_of_the_templates() {
    let root = temp_root("kinds");
    let service = service(&root);
    let mut roles = five_roles();
    roles[4]["kind"] = json!("summarizer");
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(codes(&found), vec!["enum".to_string()], "{found:?}");
}

// ---------------------------------------------------------------- 5. 主脑唯一真值

#[test]
fn the_coordinator_cannot_carry_a_second_main_model() {
    let root = temp_root("coordinator");
    let service = service(&root);

    // 与 assistantModelRef 一致：可以
    let mut roles = five_roles();
    roles[0]["modelRef"] = main_ref();
    assert_eq!(
        errors(&service, &document_with(fish_school(true, roles))),
        Vec::new()
    );

    // 不一致：这就是第二份主模型真值，拒
    let mut roles = five_roles();
    roles[0]["modelRef"] = json!({"connectionId": "conn:work", "modelId": "work-model"});
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(
        codes(&found),
        vec!["coordinator_mismatch".to_string()],
        "{found:?}"
    );
    assert!(
        found[0].path.contains("fishSchool.roles[0].modelRef"),
        "{found:?}"
    );

    // 没有主模型时，主脑也不能自己挑一个
    let mut document = document_with(fish_school(true, five_roles()));
    document["assistantModelRef"] = Value::Null;
    let found = errors(&service, &document);
    assert_eq!(
        codes(&found),
        vec!["coordinator_mismatch".to_string()],
        "{found:?}"
    );

    // 主脑的引用留空（跟随 assistantModelRef）是合法的
    let mut document = document_with(fish_school(true, five_roles()));
    document["assistantModelRef"] = Value::Null;
    document["fishSchool"]["roles"][0]["modelRef"] = Value::Null;
    assert_eq!(errors(&service, &document), Vec::new());

    // 第二个 kind=coordinator 的角色也是一份新的"主脑"
    let mut roles = five_roles();
    roles[4]["kind"] = json!("coordinator");
    let found = errors(&service, &document_with(fish_school(true, roles)));
    assert_eq!(codes(&found), vec!["duplicate".to_string()], "{found:?}");
}

// ---------------------------------------------------------------- 6. 先校验后写入

#[test]
fn a_refused_document_writes_nothing_at_all() {
    let root = temp_root("no-write");
    let service = service(&root);
    let _ = save(&service, legacy_document(), "mutation:legacy");
    let before = service
        .get(ConfigService::CONNECTIONS)
        .expect("read")
        .expect("document");
    let invalid = document_with(json!({"enabled": "yes", "roles": []}));
    match try_save(&service, invalid, "mutation:invalid") {
        Err(ConfigError::Invalid(errors)) => {
            assert!(
                errors.iter().any(|item| item.path == "fishSchool.enabled"),
                "{errors:?}"
            );
        }
        Err(other) => panic!("应当是文档非法，实际 {other:?}"),
        Ok(PatchReply::Committed(_)) => panic!("非法文档被写进去了"),
        Ok(PatchReply::Conflict(_)) => panic!("非法文档应当先被校验拒掉，不是冲突"),
    }
    let after = service
        .get(ConfigService::CONNECTIONS)
        .expect("read")
        .expect("document");
    assert_eq!(
        after.revision, before.revision,
        "被拒的保存不许推进 revision"
    );
    assert_eq!(after.document, before.document, "被拒的保存不许改文档");

    // `patch` 直接把错误交给调用方（不是 Conflict、不是静默成功）
    let refused = service.patch(
        PatchRequest {
            namespace: ConfigService::CONNECTIONS.to_string(),
            expected_revision: Some(before.revision),
            patch: document_with(json!({"enabled": true, "roles": [{"roleId": "x"}]})),
            mutation_id: "mutation:invalid-2".to_string(),
        },
        &LiveState::idle(),
    );
    match refused {
        Err(ConfigError::Invalid(errors)) => {
            assert!(
                errors
                    .iter()
                    .any(|item| item.path.contains("fishSchool.roles[0]")),
                "{errors:?}"
            );
        }
        other => panic!("应当回 Invalid，实际 {other:?}"),
    }
}

// ---------------------------------------------------------------- 7. 旧文档兼容

#[test]
fn an_old_document_without_fish_fields_round_trips_byte_for_byte() {
    let root = temp_root("legacy");
    let service = service(&root);
    let document = legacy_document();
    assert_eq!(
        errors(&service, &document),
        Vec::new(),
        "旧文档必须仍然合法"
    );
    let _ = save(&service, document.clone(), "mutation:legacy");
    assert_eq!(
        stored(&service),
        document,
        "读回来必须与存进去逐字相同：鱼群字段不许被补默认值"
    );
    assert!(
        stored(&service).get("fishSchool").is_none(),
        "没人写过 fishSchool，就不许凭空出现一个默认的"
    );
}

#[test]
fn a_partial_fish_school_block_is_read_as_the_safe_default() {
    let root = temp_root("partial");
    let service = service(&root);
    // 只写开关、不写角色：目录为空，等于"还没配人"
    let document = document_with(json!({"enabled": true}));
    assert_eq!(errors(&service, &document), Vec::new());
    // 什么都没有的 `{}`：关着、没有角色
    let document = document_with(json!({}));
    assert_eq!(errors(&service, &document), Vec::new());
    // roles 不是数组是类型错
    let found = errors(&service, &document_with(json!({"roles": {}})));
    assert_eq!(codes(&found), vec!["type".to_string()], "{found:?}");
    // enabled 不是布尔也是类型错（"yes" 不能被当成 true）
    let found = errors(&service, &document_with(json!({"enabled": "yes"})));
    assert_eq!(codes(&found), vec!["type".to_string()], "{found:?}");
}

// ---------------------------------------------------------------- 8. 新契约：只开关
#[test]
fn an_enabled_only_school_saves_and_reads_back_as_the_whole_contract() {
    let root = temp_root("enabled-only");
    let service = service(&root);
    let document = document_with(json!({"enabled": true}));
    assert_eq!(errors(&service, &document), Vec::new());
    let PatchReply::Committed(committed) =
        save(&service, document.clone(), "mutation:enabled-only")
    else {
        panic!("the enabled-only school must commit");
    };
    assert_eq!(committed.revision, 1);
    let read_back = stored(&service);
    assert_eq!(read_back["fishSchool"], json!({"enabled": true}));
    assert_eq!(read_back, document, "保存不改写或补出任何字段");

    // Turning the switch back off leaves the same one-field document.
    let off = document_with(json!({"enabled": false}));
    assert_eq!(errors(&service, &off), Vec::new());
    let _ = save(&service, off.clone(), "mutation:enabled-off");
    assert_eq!(stored(&service), off);
}

#[test]
fn legacy_roles_documents_stay_readable_and_can_be_normalised_to_the_switch() {
    let root = temp_root("legacy-normalise");
    let service = service(&root);
    // An old document with a full role directory is still accepted as-is.
    let old = document_with(fish_school(true, five_roles()));
    assert_eq!(errors(&service, &old), Vec::new());
    let _ = save(&service, old.clone(), "mutation:legacy-roles");
    assert_eq!(
        stored(&service)["fishSchool"]["roles"]
            .as_array()
            .map(Vec::len),
        Some(5),
        "old roles stay readable"
    );

    // The switch-only save (an RFC 7396 merge patch removes the old role directory with
    // `roles: null`) keeps the school on and leaves exactly `{enabled}`.
    let normalising = document_with(json!({"enabled": true, "roles": null}));
    assert_eq!(errors(&service, &normalising), Vec::new());
    let _ = save(&service, normalising, "mutation:normalise");
    let switch_only = document_with(json!({"enabled": true}));
    assert_eq!(stored(&service), switch_only);

    // Malformed legacy roles do not block the switch-only form (the normalised document no
    // longer carries them); an unknown field is still refused by the closed schema.
    let mut malformed = legacy_document();
    malformed["fishSchool"] = json!({
        "enabled": true,
        "roles": [{"roleId": "executor", "kind": "not-a-kind"}]
    });
    assert!(
        !errors(&service, &malformed).is_empty(),
        "a malformed legacy document is still not silently accepted"
    );
    assert_eq!(errors(&service, &switch_only), Vec::new());
    let unknown = document_with(json!({"enabled": true, "model": "x"}));
    assert_eq!(
        codes(&errors(&service, &unknown)),
        vec!["unknown_field".to_string()]
    );
}
