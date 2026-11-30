# -*- coding: utf-8 -*-
"""鱼群目录：从**已提交文档**读角色、模型事实、价格与实测摘要（F1 Task 2）。

设计权威：`D:/dsh-pet-4.5/docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md`
§4.1（角色目录）、§4.2（模型事实/价格/评测）、§13.1（历史行必须显示执行时快照）。
计划：`D:/dsh-pet-4.5/docs/plans/FISH-SCHOOL-F1-ROLE-CONFIG-2026-11-22.md` Task 2。

这一层是**纯函数**（零 Qt、零磁盘、零网络）：给它一份 `harness.connections` 文档，它回答
"目录里有哪些角色、每个角色用哪个模型、那个模型有哪些可说的事实"。它不做的事同样重要：

1. **不按模型名猜能力**（`model_caps.py` 已经立过这条规矩，这里只用那份三态）；
2. **不联网、不扫 evidence 目录**：实测记录里的证据引用原样搬进视图，一个字节都不打开；
3. **未知就是未知**：没写价格不是 0 元，没有实测不是 0% 通过，`facts: {}` 不是"不支持"；
4. **不暗中换模型**：一个角色没选模型就是"还没有选"，绝不替它借主脑或别的角色的模型
   （唯一的例外是设计明写的那条：主脑的模型**就是** `assistantModelRef`）；
5. **历史行只读快照**（§13.1）：给了 `task_snapshot` 就只看快照，当前目录改名/换模型
   不改写历史；旧快照缺字段就是"未知"，不套用今天的配置。

改前本模块不存在，所以这份文件的用例全部**延迟导入** `fish_catalog`：先红的是"这一层
还没有"，而不是整份文件收集失败。
"""
from __future__ import annotations

import pathlib
import re

# ---------------------------------------------------------------- 夹具


def _catalog():
    """延迟导入（见文件头：实现之前每条用例各自红）。"""
    from pet.assistant import fish_catalog

    return fish_catalog


def _pricing(**overrides):
    block = {
        "currency": "CNY",
        "inputPerMillion": 2.0,
        "outputPerMillion": 8.0,
        "source": "provider price page 2026-11-20",
        "effectiveAt": "2026-11-20",
    }
    block.update(overrides)
    return block


def _evaluation(**overrides):
    record = {
        "suite": "own:write-conflict",
        "version": "1",
        "scope": "两个任务改同一个文件时的冲突拒绝",
        "attempts": 12,
        "successes": 9,
        "tokens": 184320,
        "latencyMs": 8400,
        "cacheHits": 1200,
        "evidenceRefs": ["evidence/45/FISH-SCHOOL-EVAL-2026-11-22.md"],
        "measuredAt": "2026-11-22T06:30:00.000Z",
    }
    record.update(overrides)
    return record


def document(roles, *, enabled=True, school=True, main=True, work_models=None):
    """一份已提交的连接文档：主连接 + 力工连接（含价格/实测/一条空事实模型）。"""
    work_models = work_models if work_models is not None else [
        {
            "id": "work-model",
            "facts": {
                "contextWindow": {"value": 32768, "source": "user"},
                "maxOutputTokens": {"value": 4096, "source": "user"},
                "imageInput": {"state": "unsupported", "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"},
                "thinking": {"state": "unknown", "source": "absent"},
            },
            "pricing": _pricing(),
            "evaluation": [_evaluation()],
        },
        {"id": "bare-model", "facts": {}},
    ]
    payload = {
        "connections": [
            {
                "connectionId": "conn:main",
                "protocol": "openai_chat",
                "baseUrl": "https://main.example.invalid/v1",
                "models": [{
                    "id": "main-model",
                    "facts": {
                        "contextWindow": {"value": 131072, "source": "user"},
                        "imageInput": {"state": "supported", "source": "user"},
                    },
                }],
            },
            {
                "connectionId": "conn:work",
                "protocol": "anthropic_messages",
                "baseUrl": "https://work.example.invalid/v1",
                "models": work_models,
            },
        ],
        "assistantModelRef": (
            {"connectionId": "conn:main", "modelId": "main-model"} if main else None
        ),
        "sessionModelRefs": {},
    }
    if school:
        payload["fishSchool"] = {"enabled": bool(enabled), "roles": list(roles)}
    return payload


def role(role_id, name, kind, model_id="work-model", *, connection="conn:work", enabled=True):
    return {
        "roleId": role_id,
        "name": name,
        "kind": kind,
        "modelRef": (
            {"connectionId": connection, "modelId": model_id} if model_id else None
        ),
        "enabled": enabled,
        "instructions": "",
    }


def five_roles():
    return [
        role("coordinator", "主脑肥鱼", "coordinator", "main-model", connection="conn:main"),
        role("executor", "力工肥鱼", "executor"),
        role("planner", "策划肥鱼", "planner"),
        role("reviewer", "审核肥鱼", "reviewer", "bare-model"),
        role("custom:zh", "中文润色", "custom", ""),
    ]


def by_id(rows):
    return {row.role_id: row for row in rows}


# ---------------------------------------------------------------- 1. 目录与顺序
def test_the_four_built_in_roles_and_a_custom_role_become_rows_in_one_order():
    catalog = _catalog()
    rows = catalog.role_rows(document(five_roles()))
    assert [row.role_id for row in rows] == [
        "coordinator", "executor", "planner", "reviewer", "custom:zh"
    ], "内置四类在前（按职责模板顺序），自定义角色随后按文档顺序"
    assert [row.kind for row in rows] == [
        "coordinator", "executor", "planner", "reviewer", "custom"
    ]
    assert [row.name for row in rows] == [
        "主脑肥鱼", "力工肥鱼", "策划肥鱼", "审核肥鱼", "中文润色"
    ]
    assert all(row.state == catalog.STATE_READY for row in rows if row.role_id != "custom:zh")
    assert rows[0].from_snapshot is False


def test_the_school_switch_is_read_from_the_document_and_defaults_to_off():
    catalog = _catalog()
    assert catalog.school_enabled(document(five_roles(), enabled=True)) is True
    assert catalog.school_enabled(document(five_roles(), enabled=False)) is False
    assert catalog.school_enabled(document(five_roles(), school=False)) is False, (
        "没有 fishSchool 就是关着（旧文档一位不变）"
    )
    assert catalog.school_enabled({"fishSchool": {"enabled": "yes"}}) is False, (
        "字符串不能被当成 true"
    )
    assert catalog.school_enabled(None) is False


def test_the_four_default_roles_are_offered_as_skeletons_not_written_into_the_document():
    """设置页第一次打开要摆四张卡；但空文档读出来**一个角色都没有**（不伪造在册角色）。"""
    catalog = _catalog()
    defaults = catalog.default_roles()
    # 骨架是**可直接写进文档**的字典（roleId/name/kind/modelRef/enabled/instructions）
    assert [(row["roleId"], row["kind"]) for row in defaults] == [
        ("coordinator", "coordinator"), ("executor", "executor"),
        ("planner", "planner"), ("reviewer", "reviewer"),
    ]
    assert [row["name"] for row in defaults] == ["主脑肥鱼", "力工肥鱼", "策划肥鱼", "审核肥鱼"]
    assert all(row["modelRef"] is None for row in defaults), "骨架不许替用户先选一个模型"
    assert all(row["enabled"] is True and row["instructions"] == "" for row in defaults)
    assert catalog.role_rows({}) == ()
    assert catalog.role_rows(document([], school=False)) == ()


# ---------------------------------------------------------------- 2. 缺引用 / 停用 / 悬空
def test_a_role_without_a_model_is_unconfigured_and_never_borrows_one():
    catalog = _catalog()
    rows = by_id(catalog.role_rows(document([role("executor", "力工肥鱼", "executor", "")])))
    executor = rows["executor"]
    assert executor.state == catalog.STATE_UNCONFIGURED
    assert executor.model_ref is None
    assert executor.model_id == ""
    assert "model" in executor.missing
    assert executor.facts is None and executor.pricing is None
    assert "还没有" in executor.status_text(), executor.status_text()
    # 主脑是唯一例外：它的模型**就是** assistantModelRef（设计 §4.1），且标明来源
    rows = by_id(catalog.role_rows(
        document([role("coordinator", "主脑肥鱼", "coordinator", "")])
    ))
    coordinator = rows["coordinator"]
    assert coordinator.model_id == "main-model"
    assert coordinator.model_from_main_model is True
    assert coordinator.state == catalog.STATE_READY


def test_a_dangling_reference_is_named_not_repaired():
    catalog = _catalog()
    rows = by_id(catalog.role_rows(document([
        role("executor", "力工肥鱼", "executor", "gone-model"),
        role("planner", "策划肥鱼", "planner", connection="conn:gone"),
    ])))
    executor = rows["executor"]
    assert executor.state == catalog.STATE_MISSING_MODEL
    assert executor.model_id == "gone-model", "引用照实回显（历史与排错要看见它）"
    assert "model" in executor.missing
    assert executor.facts is None and executor.pricing is None
    assert "不在目录" in executor.status_text(), executor.status_text()
    planner = rows["planner"]
    assert planner.state == catalog.STATE_MISSING_MODEL
    assert "connection" in planner.missing
    # 没有被"修好"成别的模型
    assert planner.model_id == "work-model"


def test_a_disabled_role_keeps_its_facts_and_says_it_is_disabled():
    catalog = _catalog()
    rows = by_id(catalog.role_rows(document([
        role("executor", "力工肥鱼", "executor", enabled=False),
    ])))
    executor = rows["executor"]
    assert executor.enabled is False
    assert executor.state == catalog.STATE_DISABLED
    assert executor.facts is not None, "停用不改写「这个模型是什么」这件事"
    assert executor.pricing is not None
    assert "停用" in executor.status_text(), executor.status_text()


# ---------------------------------------------------------------- 3. 模型事实
def test_capabilities_come_from_the_model_facts_with_three_states():
    catalog = _catalog()
    facts = catalog.model_facts(
        document([]), {"connectionId": "conn:work", "modelId": "work-model"}
    )
    assert facts is not None
    assert facts.context_window == 32768
    assert facts.max_output_tokens == 4096
    assert facts.image_input is False
    assert facts.tool_calling is True
    assert facts.thinking is None, "unknown 就是 unknown，不是 False"
    assert "未知" in facts.text(), facts.text()
    assert "不支持" in facts.text(), "三态仍要读得出「不支持」，不能与「未知」合并"


def test_a_model_with_no_facts_declared_is_unknown_everywhere():
    catalog = _catalog()
    facts = catalog.model_facts(
        document([]), {"connectionId": "conn:work", "modelId": "bare-model"}
    )
    assert facts is not None
    assert facts.context_window is None
    assert facts.image_input is None
    assert facts.tool_calling is None
    # 目录里根本没有这条模型：不是「未知能力」，是没有这条模型
    assert catalog.model_facts(
        document([]), {"connectionId": "conn:work", "modelId": "nope"}
    ) is None


# ---------------------------------------------------------------- 4. 价格
def test_pricing_is_read_from_the_current_document_and_missing_rates_stay_unknown():
    catalog = _catalog()
    pricing = catalog.model_pricing(
        document([]), {"connectionId": "conn:work", "modelId": "work-model"}
    )
    assert pricing is not None
    assert pricing.currency == "CNY"
    assert pricing.input_per_million == 2.0
    assert pricing.output_per_million == 8.0
    assert pricing.cached_input_per_million is None, "没写的缓存价是未知，不是 0"
    assert pricing.effective_at == "2026-11-20"
    assert "缓存" in pricing.text() and "未知" in pricing.text(), pricing.text()
    # 没有价格块 = 未设置价格，不是 0 元
    assert catalog.model_pricing(
        document([]), {"connectionId": "conn:work", "modelId": "bare-model"}
    ) is None


def test_a_role_shows_the_unknown_price_copy_instead_of_a_number():
    catalog = _catalog()
    rows = by_id(catalog.role_rows(document(five_roles())))
    assert rows["reviewer"].pricing is None
    assert rows["reviewer"].pricing_text == catalog.PRICING_UNKNOWN_TEXT
    assert "未设置" in catalog.PRICING_UNKNOWN_TEXT
    assert "0" not in catalog.PRICING_UNKNOWN_TEXT


# ---------------------------------------------------------------- 5. 评测摘要
def test_an_evaluation_summary_carries_attempts_rate_and_evidence():
    catalog = _catalog()
    summary = catalog.evaluation_summary(
        document([]), {"connectionId": "conn:work", "modelId": "work-model"}
    )
    assert summary is not None
    assert summary.suite == "own:write-conflict"
    assert summary.attempts == 12
    assert summary.successes == 9
    assert summary.runs == 1
    assert summary.evidence_refs == ("evidence/45/FISH-SCHOOL-EVAL-2026-11-22.md",)
    assert abs(summary.success_rate() - 0.75) < 1e-9
    assert summary.small_sample is True, "12 次是小样本，设计要的是「小样本观察」"
    assert "小样本" in summary.text(), summary.text()
    assert summary.latency_ms == 8400 and summary.tokens == 184320


def test_repeated_runs_of_the_same_suite_add_up_and_other_suites_stay_separate():
    catalog = _catalog()
    records = [
        _evaluation(attempts=20, successes=15, measuredAt="2026-11-20T00:00:00.000Z",
                    evidenceRefs=["evidence/a.md"]),
        _evaluation(attempts=10, successes=10, measuredAt="2026-11-22T00:00:00.000Z",
                    evidenceRefs=["evidence/b.md"]),
        _evaluation(suite="own:other", attempts=3, successes=3,
                    measuredAt="2026-11-22T01:00:00.000Z"),
    ]
    summary = catalog.evaluation_summary(
        document([], work_models=[{"id": "work-model", "facts": {}, "evaluation": records}]),
        {"connectionId": "conn:work", "modelId": "work-model"},
        suite="own:write-conflict",
    )
    assert summary is not None
    assert (summary.attempts, summary.successes, summary.runs) == (30, 25, 2)
    assert summary.small_sample is False, "同一套跑满 30 次就不再是小样本"
    assert summary.measured_at == "2026-11-22T00:00:00.000Z"
    assert summary.evidence_refs == ("evidence/a.md", "evidence/b.md"), "证据按出现顺序去重"


def test_no_evaluation_means_unknown_and_not_a_zero_score():
    catalog = _catalog()
    assert catalog.evaluation_summary(
        document([]), {"connectionId": "conn:work", "modelId": "bare-model"}
    ) is None
    rows = by_id(catalog.role_rows(document(five_roles())))
    assert rows["reviewer"].evaluation is None
    assert rows["reviewer"].evaluation_text == catalog.EVALUATION_UNKNOWN_TEXT
    assert "还没有实测" in catalog.EVALUATION_UNKNOWN_TEXT
    assert "0" not in catalog.EVALUATION_UNKNOWN_TEXT


def test_a_broken_record_is_skipped_rather_than_read_as_a_score():
    catalog = _catalog()
    records = [
        _evaluation(attempts=0),                 # 0 次尝试不是成绩
        {"suite": "own:write-conflict"},         # 缺一切
        "not-a-record",
        _evaluation(attempts=5, successes=5),
    ]
    summary = catalog.evaluation_summary(
        document([], work_models=[{"id": "work-model", "facts": {}, "evaluation": records}]),
        {"connectionId": "conn:work", "modelId": "work-model"},
    )
    assert summary is not None
    assert (summary.attempts, summary.successes) == (5, 5), (
        "坏记录被跳过；把 0 次尝试算进去会让通过率凭空变低"
    )


# ---------------------------------------------------------------- 6. 历史快照优先
def test_a_snapshot_row_never_reads_the_current_catalog():
    catalog = _catalog()
    snapshot = {
        "roleId": "executor",
        "roleName": "力工肥鱼",
        "kind": "executor",
        "connectionId": "conn:work",
        "modelId": "work-model",
        "protocol": "anthropic_messages",
        "configRevision": 7,
    }
    document_now = document([
        role("executor", "施工队长", "executor", "bare-model"),
    ])
    rows = catalog.role_rows(document_now, task_snapshot=snapshot)
    assert len(rows) == 1, "历史行只讲快照里那一条，不把今天的目录一起端出来"
    row = rows[0]
    assert row.name == "力工肥鱼", "配置改名不许改历史"
    assert row.model_id == "work-model", "配置换模型不许改历史"
    assert row.connection_id == "conn:work"
    assert row.protocol == "anthropic_messages"
    assert row.config_revision == 7
    assert row.from_snapshot is True
    # 价格/评测/能力不在这份快照里，所以是未知——不许拿今天文档里的值补上
    assert row.pricing is None and row.evaluation is None and row.facts is None
    assert row.pricing_text == catalog.PRICING_UNKNOWN_TEXT
    assert row.evaluation_text == catalog.EVALUATION_UNKNOWN_TEXT


def test_an_old_snapshot_missing_role_fields_is_unknown_not_defaulted():
    catalog = _catalog()
    rows = catalog.role_rows(
        document(five_roles()),
        task_snapshot={"connectionId": "conn:work", "modelId": "work-model"},
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.state == catalog.STATE_UNKNOWN
    assert row.name == "" and row.kind == ""
    assert row.model_id == "work-model", "旧快照里有的那几格照实显示"
    assert "未知" in row.status_text(), row.status_text()
    assert "roleId" in row.missing and "kind" in row.missing


# ---------------------------------------------------------------- 7. 不崩、不猜、不外联
def test_garbage_in_never_raises_and_never_invents_a_model():
    catalog = _catalog()
    for junk in (
        None, {}, [], "document", 7,
        {"fishSchool": None},
        {"fishSchool": {"roles": "nope"}},
        {"fishSchool": {"roles": [None, 1, "x", {}]}},
        {"fishSchool": {"roles": [{"roleId": "a", "kind": "wat"}]}},
        {"connections": "nope"},
    ):
        rows = catalog.role_rows(junk)
        assert isinstance(rows, tuple)
        for row in rows:
            assert row.model_id == "", "任何垃圾输入都不许变出一个模型"
    assert catalog.role_rows(document(five_roles()), task_snapshot="junk") == ()
    assert catalog.role_rows(document(five_roles()), task_snapshot={})[0].state == (
        catalog.STATE_UNKNOWN
    )


def test_the_module_never_opens_a_file_or_a_socket():
    """证据引用只是字符串：这一层不扫 evidence、不联网（设计 §4.2 最后一条）。"""
    import builtins

    catalog = _catalog()
    fish_catalog = catalog

    source = pathlib.Path(fish_catalog.__file__).read_text(encoding="utf-8")
    imported = {
        match.split(".")[0]
        for match in re.findall(r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)", source, re.M)
    }
    assert imported & {"socket", "urllib", "http", "requests", "pathlib", "subprocess"} == set(), (
        imported
    )

    def refuse(*_args, **_kwargs):
        raise AssertionError("鱼群目录不许打开任何文件（证据引用只是字符串）")

    # 预热一次：`model_caps.limit_value` 内部是**延迟导入**（`pet.chat.models` 那一份
    # "什么算合法上限"的判断）。第一次调用会 import 那个模块（于是读盘），之后不再读。
    # 不预热的话这条用例会因为"谁先跑"而假红——它要钉的是**读文档本身**不碰文件。
    catalog.role_rows(document(five_roles()))
    original = builtins.open
    builtins.open = refuse
    try:
        rows = catalog.role_rows(document(five_roles()))
    finally:
        builtins.open = original
    assert len(rows) == 5
    assert rows[1].evaluation is not None
    assert rows[1].evaluation.evidence_refs, "证据引用照实搬进视图，但一个字节都不读"


# ------------------------- 5. 凭据可用性：与"目录 ready"是**两个**事实（F2 Task 3 复审）
def test_a_ready_role_without_a_key_is_not_reported_as_available():
    """目录 ready（模型在册）+ 连接没有 key ⇒ 不是"可用"，而是"缺密钥"。

    复审发现的正是这一条：页面只看目录，缺 `credentialRef`/钥匙串里没有 key 的角色照样
    显示「可用」，直到 spawn 才被拒。
    """
    catalog = _catalog()
    assert catalog.merged_state(catalog.STATE_READY, catalog.CREDENTIAL_PRESENT) == (
        catalog.STATE_READY)
    assert catalog.merged_state(catalog.STATE_READY, catalog.CREDENTIAL_MISSING_KEY) == (
        catalog.STATE_MISSING_KEY)
    assert catalog.merged_state(catalog.STATE_READY, catalog.CREDENTIAL_MISSING_REF) == (
        catalog.STATE_MISSING_KEY)
    # 读不出来 = **未知**，不是可用、也不是缺
    assert catalog.merged_state(catalog.STATE_READY, catalog.CREDENTIAL_UNKNOWN) == (
        catalog.STATE_KEY_UNKNOWN)
    assert catalog.merged_state(catalog.STATE_READY, "") == catalog.STATE_KEY_UNKNOWN
    # 这条连接**不认证**（`authMode: none`）：没有钥匙不是它的缺口，与"有 key"同一条路
    # （报成"缺密钥"就会把一条跑得起来的角色说成坏的）
    assert catalog.merged_state(catalog.STATE_READY, catalog.CREDENTIAL_NOT_REQUIRED) == (
        catalog.STATE_READY)
    assert catalog.merged_state(catalog.STATE_READY, catalog.CREDENTIAL_NOT_REQUIRED,
                                limits=False) == catalog.STATE_MISSING_LIMITS


def test_the_directory_state_wins_when_the_role_is_not_ready_at_all():
    """目录本身不是 ready 时凭据不参与——不能把"还没选模型"说成"缺密钥"。"""
    catalog = _catalog()
    for state in (catalog.STATE_DISABLED, catalog.STATE_UNCONFIGURED,
                  catalog.STATE_MISSING_MODEL, catalog.STATE_UNKNOWN):
        assert catalog.merged_state(state, catalog.CREDENTIAL_MISSING_KEY) == state
        assert catalog.merged_state(state, catalog.CREDENTIAL_UNKNOWN) == state


def test_the_two_new_states_have_words_and_never_claim_availability():
    """屏上那句话：状态词必须在 `settings_copy.FISH_STATE_LABELS` 里，且都不是「可用」。"""
    from pet.assistant import settings_copy

    catalog = _catalog()

    for state in (catalog.STATE_MISSING_KEY, catalog.STATE_KEY_UNKNOWN):
        assert state in settings_copy.FISH_STATE_LABELS, state
        label = settings_copy.FISH_STATE_LABELS[state]
        assert label and "可用" not in label, (state, label)
    assert settings_copy.FISH_STATE_LABELS[catalog.STATE_MISSING_KEY] == "缺密钥"
    assert settings_copy.FISH_STATE_LABELS[catalog.STATE_KEY_UNKNOWN] == "密钥未知"
