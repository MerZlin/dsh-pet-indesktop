# -*- coding: utf-8 -*-
"""F2 Task 4：主脑看到的**角色目录**（鱼群开启时的一段稳定提示）。

设计权威：`D:/dsh-pet-4.5/docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md`
§4.1（角色目录）、§7（角色目录放稳定配置段，任务动态状态只追加到尾部）、§10（失败与恢复）。

这一段能说出来的每一句都必须来自**已提交文档与真实状态**，不许按名字猜：

1. 鱼群**关着**时一个字都不注入（F0/F1 的旧行为逐字节不变），roleId spawn 由 Harness
   自己拒绝（`fish_school_provider` 里那条既有用例）；
2. 开着时只列**已启用 + 目录 ready + 这条连接有 key** 的角色；停用 / 未配置 / 模型不在
   目录里 / 缺密钥 / 密钥状态未知 ⇒ 进"不可派单"那一行，附原因；
3. 缺信息一律 unknown：没有价目就是「价格 未知」，没有实测就是「实测 未知」，能力未声明
   就是「工具 未知」——不补 0、不写"免费"、不写"通过率 0%"；
4. 目录是**稳定段**：同一份已提交文档 + 同一批凭据状态 ⇒ 同一段字节；任务进度（账本/计划/
   时间）仍在它后面，改进度不改这一段；
5. 批量与排队是真的（F3）：可以一次派多个角色，并行名额满了就排队——文字既不许再说
   "没有批量派发"，也不许暗示有固定队伍或固定批次；
6. 目录里没有密钥值，也没有凭据条目名。
"""

from __future__ import annotations

import copy

import pytest

from pet.assistant import fish_catalog, harness_context, prompt, settings_copy

NOW = "2026-11-22T16:00:00+08:00"


def _facts(context=None, output=None, image=None, tool=None, thinking=None):
    facts = {}
    if context is not None:
        facts["contextWindow"] = {"value": context, "source": "user"}
    if output is not None:
        facts["maxOutputTokens"] = {"value": output, "source": "user"}
    for key, value in (("imageInput", image), ("toolCalling", tool), ("thinking", thinking)):
        if value is not None:
            facts[key] = {"state": value, "source": "user"}
    return facts


def _document(*, school: bool = True, roles=None, connections=None) -> dict:
    """一份已提交的 `harness.connections`：三条连接，五种角色形态。"""
    document = {
        "connections": connections if connections is not None else [
            {"connectionId": "conn:main", "label": "主连接", "protocol": "openai_chat",
             "baseUrl": "https://main.example.invalid/v1", "credentialRef": "provider/main",
             "models": [{"id": "main-model", "facts": _facts(131072, 8192, "supported")}]},
            {"connectionId": "conn:work", "label": "力工连接", "protocol": "openai_chat",
             "baseUrl": "https://work.example.invalid/v1", "credentialRef": "provider/work",
             "models": [{"id": "work-model",
                         "facts": _facts(32768, 4096, "unsupported", "supported"),
                         "pricing": {"currency": "CNY", "inputPerMillion": 2.0,
                                     "outputPerMillion": 8.0, "source": "price page",
                                     "effectiveAt": "2026-11-20"},
                         "evaluation": [{"suite": "own:write-conflict", "version": "1",
                                         "scope": "冲突拒绝", "attempts": 12, "successes": 9,
                                         "evidenceRefs": ["evidence/45/FISH-SCHOOL-EVAL.md"],
                                         "measuredAt": "2026-11-22T06:30:00.000Z"}]}]},
            {"connectionId": "conn:review", "label": "审核连接",
             "protocol": "anthropic_messages", "baseUrl": "https://review.example.invalid/v1",
             "credentialRef": "provider/review",
             "models": [{"id": "review-model", "facts": _facts(16384, 2048)}]},
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model",
                              "protocol": "openai_chat"},
    }
    if roles is not None:
        document["fishSchool"] = {"enabled": bool(school), "roles": roles}
    elif school:
        document["fishSchool"] = {"enabled": True, "roles": _roles()}
    return document


def _roles() -> list[dict]:
    return [
        {"roleId": "coordinator", "name": "主脑肥鱼", "kind": "coordinator",
         "modelRef": {"connectionId": "conn:main", "modelId": "main-model"},
         "enabled": True, "instructions": ""},
        {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
         "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
         "enabled": True, "instructions": "只改我点名的目录。"},
        {"roleId": "reviewer", "name": "审核肥鱼", "kind": "reviewer",
         "modelRef": {"connectionId": "conn:review", "modelId": "review-model"},
         "enabled": True, "instructions": ""},
        {"roleId": "planner", "name": "策划肥鱼", "kind": "planner",
         "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
         "enabled": False, "instructions": ""},
        {"roleId": "custom:1", "name": "中文润色", "kind": "custom",
         "modelRef": None, "enabled": True, "instructions": ""},
    ]


def _states(**overrides) -> dict:
    states = {"conn:main": fish_catalog.CREDENTIAL_PRESENT,
              "conn:work": fish_catalog.CREDENTIAL_PRESENT,
              "conn:review": fish_catalog.CREDENTIAL_PRESENT}
    states.update(overrides)
    return states


def _catalog_text(document, states=None) -> str:
    available, unavailable = fish_catalog.catalog_entries(
        document, _states() if states is None else states)
    return prompt.role_catalog(available, unavailable)


# ---------------------------------------------------------------- 1. 关着就一个字都没有
def test_a_closed_school_contributes_no_catalog_text():
    assert _catalog_text(_document(school=False)) == ""
    # 没有 fishSchool 的文档（F0/F1 之前的老配置）同样没有这一段
    assert _catalog_text(_document(school=False)) == ""
    assert prompt.role_catalog((), ()) == ""


def test_the_prompt_without_a_catalog_is_byte_identical_to_before():
    """`role_catalog_text` 缺省 / 空串 ⇒ 与改动前的 messages 逐字节相同（F0/F1 旧行为）。"""
    base = prompt.build_assistant_messages(user_text="帮我看一下这个文件")
    for empty in (None, "", "   "):
        assert prompt.build_assistant_messages(
            user_text="帮我看一下这个文件", role_catalog_text=empty) == base


# ---------------------------------------------------------------- 2. 只列能派单的
def test_only_enabled_ready_roles_with_a_key_are_offered():
    text = _catalog_text(_document())
    available, unavailable = fish_catalog.catalog_entries(_document(), _states())
    assert [view.role_id for view in available] == ["coordinator", "executor", "reviewer"]
    reasons = {view.role_id: reason for view, reason in unavailable}
    assert reasons == {"planner": fish_catalog.STATE_DISABLED,
                       "custom:1": fish_catalog.STATE_UNCONFIGURED}, reasons
    # 每一行都点名 roleId、职责与模型
    assert "executor" in text and "力工" in text and "work-model" in text
    assert "planner" not in text.split("不可派单")[0], "停用的角色混进了可派单那一段"
    # 不可派单那一段点名原因
    tail = text.split("不可派单", 1)[1]
    assert "planner" in tail and "已停用" in tail
    assert "custom:1" in tail and "还没有选模型" in tail


def test_a_role_without_a_key_or_with_an_unknown_state_is_not_offered():
    document = _document()
    states = _states(**{"conn:work": fish_catalog.CREDENTIAL_MISSING_KEY,
                        "conn:review": fish_catalog.CREDENTIAL_UNKNOWN})
    available, unavailable = fish_catalog.catalog_entries(document, states)
    assert [view.role_id for view in available] == ["coordinator"]
    reasons = {view.role_id: reason for view, reason in unavailable}
    assert reasons["executor"] == fish_catalog.STATE_MISSING_KEY
    assert reasons["reviewer"] == fish_catalog.STATE_KEY_UNKNOWN
    text = prompt.role_catalog(available, unavailable)
    tail = text.split("不可派单", 1)[1]
    assert "缺密钥" in tail and "密钥未知" in tail


def test_a_missing_connection_reference_hicks_out_of_the_catalogue():
    """引用的连接/模型不在目录里：不进可派单（`_view.state` 已经不是 ready）。"""
    document = _document()
    document["connections"] = [row for row in document["connections"]
                               if row["connectionId"] != "conn:review"]
    available, unavailable = fish_catalog.catalog_entries(document, _states())
    assert [view.role_id for view in available] == ["coordinator", "executor"]
    reasons = {view.role_id: reason for view, reason in unavailable}
    assert reasons["reviewer"] == fish_catalog.STATE_MISSING_MODEL, reasons


# ---------------------------------------------------------------- 3. 未知就是未知
def test_unknown_price_and_small_sample_are_stated_as_such():
    document = _document()
    available, _unavailable = fish_catalog.catalog_entries(document, _states())
    text = prompt.role_catalog(available, ())
    # 力工有价目与实测；审核没有
    executor_line = next(line for line in text.splitlines() if "executor" in line)
    reviewer_line = next(line for line in text.splitlines() if "reviewer" in line)
    assert "价格 已知" in executor_line, executor_line
    assert "价格 未知" in reviewer_line, reviewer_line
    assert "实测 未知" in reviewer_line, reviewer_line
    # 12 次里 9 次通过 = 小样本（`MAX_RELIABLE_ATTEMPTS` = 20）：要如实标出来
    assert "小样本" in executor_line, executor_line
    assert "12 次里 9 次通过" in executor_line, executor_line
    # 审核那条只声明了窗口：没声明的几项必须是"未知"，不是"不支持"
    assert "工具 未知" in reviewer_line, reviewer_line
    assert "不支持" not in reviewer_line, reviewer_line


def test_a_large_enough_sample_is_not_called_small():
    document = copy.deepcopy(_document())
    document["connections"][1]["models"][0]["evaluation"] = [{
        "suite": "own:write-conflict", "version": "1", "scope": "冲突拒绝",
        "attempts": 40, "successes": 38, "evidenceRefs": ["evidence/45/x.md"],
        "measuredAt": "2026-11-22T06:30:00.000Z"}]
    available, _ = fish_catalog.catalog_entries(document, _states())
    text = prompt.role_catalog(available, ())
    executor_line = next(line for line in text.splitlines() if "executor" in line)
    assert "小样本" not in executor_line, executor_line
    assert "40 次里 38 次通过" in executor_line, executor_line


def test_a_model_without_both_limits_is_not_offered_even_with_a_key():
    """成对声明窗口/输出才派得出去（`UndeclaredLimits`）：缺一项就不是"可用"。"""
    for facts in (_facts(16384),                      # 只有窗口
                  _facts(None, 2048),                 # 只有输出
                  {}):                                # 什么都没声明
        document = copy.deepcopy(_document())
        document["connections"][2]["models"][0]["facts"] = facts
        available, unavailable = fish_catalog.catalog_entries(document, _states())
        assert "reviewer" not in [view.role_id for view in available], facts
        reasons = {view.role_id: reason for view, reason in unavailable}
        assert reasons["reviewer"] == fish_catalog.STATE_MISSING_LIMITS, (facts, reasons)
    document = copy.deepcopy(_document())
    document["connections"][2]["models"][0]["facts"] = _facts(16384)
    tail = _catalog_text(document).split("不可派单", 1)[1]
    assert "reviewer（没声明上下文/输出）" in tail, tail


# ---------------------------------------------------------------- 4. 稳定段与动态尾
def test_the_catalog_is_a_stable_segment_ahead_of_the_progress(tmp_path):
    """同一份文档 ⇒ 目录字节不变；本轮进度（恢复段/时间块）仍在它后面。"""
    document = _document()
    states = _states()
    block = prompt.role_catalog(*fish_catalog.catalog_entries(document, states))
    assert block and _catalog_text(document, states) == block, "同一份文档要产出同一段字节"

    config = _config(tmp_path, document)
    first = harness_context.build(
        config, user_text="第一批待办", now=_now(),
        recovery_text="上一轮没做完：补齐验收清单")
    second = harness_context.build(
        config, user_text="第二批待办", now=_now(),
        recovery_text="上一轮没做完：更新进度")
    # 目录在**两轮**里逐字节相同，而且只出现一次
    assert first.system.count(block) == 1 and second.system.count(block) == 1
    # 稳定段：目录之前的每一段（人设/规则/引擎事实/工作区）两轮完全一致
    head_first = first.system[:first.system.index(block)]
    head_second = second.system[:second.system.index(block)]
    assert head_first == head_second, "目录之前的前缀被这一轮的措辞改动了"
    # 动态尾：这一轮的恢复段在目录**之后**
    marker = "上一轮没做完"
    assert first.system.index(block) < first.system.index(marker)
    assert second.system.index(block) < second.system.index(marker)
    # 事实也报在结构化上下文里（排查"到底注入了没有"时不必去猜）
    assert first.structured["roleCatalogChars"] == len(block)


# ---------------------------------------------------------------- 5. 不许漏密钥
def test_the_catalog_never_carries_a_key_or_a_credential_reference():
    from pet.assistant import harness_session as session_mod

    document = _document()
    states = session_mod.connection_credential_states(
        document, get_secret=lambda reference: "sk-catalog-must-not-leak")
    text = prompt.role_catalog(*fish_catalog.catalog_entries(document, states))
    assert "sk-catalog-must-not-leak" not in text
    assert "provider/" not in text, "凭据条目名不该进提示词"


# ---------------------------------------------------------------- 6. 注入面（真 build）
def test_an_open_school_puts_the_catalog_into_the_system_prompt(tmp_path):
    config = _config(tmp_path, _document())
    context = harness_context.build(config, user_text="帮我开工", now=_now())
    assert "【鱼群角色】" in context.system
    assert "executor" in context.system and "work-model" in context.system
    assert context.structured["roleCatalogChars"] > 0
    # 用户那句话仍在 user 消息里（目录不许吞掉本轮请求）
    assert "帮我开工" in context.user
    # 它真的随提交载荷走（`payload.context.system` 是 Harness 收到的那一份）
    payload = harness_context.payload_for(context)
    assert "【鱼群角色】" in payload["context"]["system"]
    assert "【鱼群角色】" in payload["text"]


def test_a_closed_school_leaves_the_context_byte_identical(tmp_path, monkeypatch):
    """关着时这一段**完全不存在**：与"把目录强行置空"的构建逐字节相同（F0/F1 旧行为）。"""
    config = _config(tmp_path, _document(school=False))
    natural = harness_context.build(config, user_text="整理一下待办", now=_now())
    monkeypatch.setattr(harness_context, "_role_catalog_text", lambda _config: "")
    forced = harness_context.build(config, user_text="整理一下待办", now=_now())
    assert natural.text == forced.text
    assert natural.structured["roleCatalogChars"] == 0
    assert "【鱼群角色】" not in natural.system


# ---------------------------------------------------------------- 夹具
def _now():
    from datetime import datetime

    return datetime.fromisoformat(NOW)


def _config(tmp_path, document: dict):
    from pet.config import Config

    config = Config(base=tmp_path / "config-root")
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    import json
    import sqlite3

    with sqlite3.connect(store / "harness.sqlite3") as database:
        database.execute("CREATE TABLE config_documents "
                         "(namespace TEXT, document TEXT)")
        database.execute("INSERT INTO config_documents VALUES (?, ?)",
                         ("harness.connections", json.dumps(document)))
    config.set("assistant_harness_root", str(store))
    return config


@pytest.fixture(autouse=True)
def _no_keychain(monkeypatch):
    from pet.chat import models

    monkeypatch.setattr(models.SecretStore, "available", property(lambda self: True),
                        raising=True)
    monkeypatch.setattr(models.SecretStore, "get",
                        lambda self, reference: f"key-for-{reference}", raising=True)
