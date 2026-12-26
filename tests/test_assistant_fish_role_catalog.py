# -*- coding: utf-8 -*-
"""鱼群开启时的**自动委派策略**段（替代手工角色目录）。

契约：

1. 鱼群**关着**时一个字都不注入（单 Agent 行为与改动前逐字节一致）；
2. 开着时注入一段短、稳定的自动委派策略：按任务判断是否值得拆分（可独立描述、可并行、
   可各自验证、写入不冲突）；子任务描述自包含并给出输入范围/验收标准/产物位置，由 Harness
   自动分配角色与模型；父 Agent 负责总目标/整合/验收；子任务有独立上下文与回报；
   简单任务不强行组队；
3. 不列手工角色目录、不要求模型填 roleId / modelRef；
4. 稳定段：同一开关状态就是同一段字节，动态进度仍在它后面；
5. 它真的随提交载荷走（`payload.context.system` / `payload.text`）。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from pet.assistant import fish_catalog, harness_context, prompt

NOW = "2026-11-22T16:00:00+08:00"


def _document(*, school: bool = True, roles=None) -> dict:
    document = {
        "connections": [
            {"connectionId": "conn:main", "label": "主连接", "protocol": "openai_chat",
             "baseUrl": "https://main.example.invalid/v1", "credentialRef": "provider/main",
             "models": [{"id": "main-model", "facts": {
                 "contextWindow": {"value": 131072, "source": "user"},
                 "maxOutputTokens": {"value": 8192, "source": "user"}}}]},
            {"connectionId": "conn:work", "label": "力工连接", "protocol": "openai_chat",
             "baseUrl": "https://work.example.invalid/v1", "credentialRef": "provider/work",
             "models": [{"id": "work-model", "facts": {
                 "contextWindow": {"value": 32768, "source": "user"},
                 "maxOutputTokens": {"value": 4096, "source": "user"}}}]},
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model",
                              "protocol": "openai_chat"},
    }
    if roles is not None:
        document["fishSchool"] = {"enabled": bool(school), "roles": roles}
    elif school:
        document["fishSchool"] = {"enabled": True}
    return document


def _config(tmp_path, document: dict):
    from pet.config import Config

    config = Config(base=tmp_path / "config-root")
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(store / "harness.sqlite3") as database:
        database.execute("CREATE TABLE config_documents "
                         "(namespace TEXT, document TEXT)")
        database.execute("INSERT INTO config_documents VALUES (?, ?)",
                         ("harness.connections", json.dumps(document)))
    config.set("assistant_harness_root", str(store))
    return config


def _now():
    from datetime import datetime

    return datetime.fromisoformat(NOW)


# ---------------------------------------------------------------- 1. 关着就一个字都没有
def test_a_closed_school_contributes_no_delegation_text(tmp_path):
    assert prompt.auto_delegation()
    closed = _config(tmp_path / "closed", _document(school=False))
    assert harness_context._delegation_text(closed) == ""
    # 只有旧的 main 字段、没有 fishSchool 的文档同样关着
    bare = _document(school=False)
    bare.pop("fishSchool", None)
    assert fish_catalog.school_enabled(bare) is False


def test_the_prompt_without_delegation_is_byte_identical_to_before():
    """`delegation_text` 缺省 / 空串 ⇒ 与不注入时的 messages 逐字节相同。"""
    base = prompt.build_assistant_messages(user_text="帮我看一下这个文件")
    for empty in (None, "", "   "):
        assert prompt.build_assistant_messages(
            user_text="帮我看一下这个文件", delegation_text=empty) == base


# ---------------------------------------------------------------- 2. 开着时的自动委派策略
def test_an_open_school_returns_the_stable_auto_delegation_policy():
    document = _document()
    assert fish_catalog.school_enabled(document) is True
    text = prompt.auto_delegation()
    assert text.startswith(prompt.AUTO_DELEGATION_HEAD)
    for phrase in (
        "只有任务能拆出相互独立、可并行的子问题",
        "已有可查对象或可交付产物时才派子任务",
        "纯粹的问答",
        "与主干耦合",
        "自己做完",
        "说明一句为什么不必派",
        "不要为“先探查”凭空派",
        "不要拖到收尾才派",
        "自动分派的只读子任务只能读文件、不能执行命令",
        "由主模型自己做",
        "派给能写能执行的执行角色",
        "涉及多个文件或多种产物",
        "至少先派 1 个只读子任务做独立规划或核查",
        "只写一个明确问题",
        "自包含",
        "输入范围",
        "验收标准",
        "产物位置",
        "Harness 会自动",
        "角色和模型",
        "不用指定角色、roleId 或模型",
        "独立上下文",
        "回报结果",
        "总目标",
        "验收",
    ):
        assert phrase in text, (phrase, text)
    assert "动手前先做一件事" not in text


def test_the_policy_does_not_list_manual_role_catalog_or_model_details():
    text = prompt.auto_delegation()
    for banned in ("【鱼群角色】", "不可派单", "roleId｜", "work-model", "main-model",
                   "价格 已知", "实测", "并行子任务上限", "taskChildren"):
        assert banned not in text, (banned, text)


def test_the_same_switch_state_produces_the_same_bytes_even_with_legacy_roles(tmp_path):
    plain = _config(tmp_path / "plain", _document())
    legacy = _config(tmp_path / "legacy", _document(roles=[
        {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
         "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
         "enabled": True, "instructions": ""},
    ]))
    assert harness_context._delegation_text(plain) == harness_context._delegation_text(legacy)
    assert harness_context._delegation_text(plain) == prompt.auto_delegation()


def test_the_policy_never_carries_a_key_or_a_credential_reference():
    text = prompt.auto_delegation()
    assert "sk-" not in text
    assert "provider/" not in text


# ---------------------------------------------------------------- 3. 稳定段与动态尾
def test_the_policy_is_a_stable_segment_ahead_of_the_progress(tmp_path):
    document = _document()
    block = prompt.auto_delegation()
    config = _config(tmp_path, document)
    first = harness_context.build(
        config, user_text="第一批待办", now=_now(),
        recovery_text="上一轮没做完：补齐验收清单")
    second = harness_context.build(
        config, user_text="第二批待办", now=_now(),
        recovery_text="上一轮没做完：更新进度")
    assert first.system.count(block) == 1 and second.system.count(block) == 1
    head_first = first.system[:first.system.index(block)]
    head_second = second.system[:second.system.index(block)]
    assert head_first == head_second, "策略段之前的前缀被这一轮的措辞改动了"
    marker = "上一轮没做完"
    assert first.system.index(block) < first.system.index(marker)
    assert second.system.index(block) < second.system.index(marker)
    assert first.structured["roleCatalogChars"] == len(block)


# ---------------------------------------------------------------- 4. 注入面（真 build）
def test_an_open_school_puts_the_policy_into_the_system_prompt(tmp_path):
    config = _config(tmp_path, _document())
    context = harness_context.build(config, user_text="帮我开工", now=_now())
    assert prompt.AUTO_DELEGATION_HEAD in context.system
    assert context.structured["roleCatalogChars"] == len(prompt.auto_delegation())
    assert "帮我开工" in context.user
    payload = harness_context.payload_for(context)
    assert prompt.AUTO_DELEGATION_HEAD in payload["context"]["system"]
    assert prompt.AUTO_DELEGATION_HEAD in payload["text"]


def test_a_closed_school_leaves_the_context_byte_identical(tmp_path, monkeypatch):
    """关着时这一段**完全不存在**：与强制置空的构建逐字节相同。"""
    config = _config(tmp_path / "closed", _document(school=False))
    natural = harness_context.build(config, user_text="整理一下待办", now=_now())
    monkeypatch.setattr(harness_context, "_delegation_text", lambda _config: "")
    forced = harness_context.build(config, user_text="整理一下待办", now=_now())
    assert natural.text == forced.text
    assert natural.structured["roleCatalogChars"] == 0
    assert prompt.AUTO_DELEGATION_HEAD not in natural.system


@pytest.fixture(autouse=True)
def _no_keychain(monkeypatch):
    from pet.chat import models

    monkeypatch.setattr(models.SecretStore, "available", property(lambda self: True),
                        raising=True)
    monkeypatch.setattr(models.SecretStore, "get",
                        lambda self, reference: f"key-for-{reference}", raising=True)
