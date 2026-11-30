# -*- coding: utf-8 -*-
"""N06-3：一个 Harness 回合里，同一份记忆只能有**一个**注入者。

一个 Harness 回合的 system 事实本来有两个注入者：

* **Harness 自己**——`crates/pet-harness/src/memory_inject.rs:70-105` 读同一份 store
  （user 恒查、workspace/persona 按 id 查、session 不查），`:183-208` 每行渲染成
  `[scope/kind] 正文 (id …, revision …, observed …, source: …)`，进系统提示词第 3 段
  （`crates/pet-loop/src/lib.rs:3580-3582`），并写 `memory_injected` 审计；
* **产品侧**——`pet/chat/memory.py::memory_payload` 生成 `MemoryPayload`，
  `pet/assistant/prompt.py::harness_engine_context` 拼成另一段 system，由
  `pet/assistant/harness_context.py`（`chat_settings` 那条装配链）送进提交载荷。

两条都在时，同一条 user 域事实进同一个 system prompt 两次，措辞与格式都不同：浪费
窗口，而且两段各自可能"更旧/更新"，模型没法判断哪一句成立。本组用例钉住三件事：

1. Harness 回合的 system 事实里，一条 user 域事实只出现**一次**（Harness 那份）；
2. 普通 AI 对话（`pet/chat/prompt.py::PromptBuilder.build_messages`）照旧注入产品侧
   那份，**来源仍是 `ChatMemory`**——分流不许顺手关掉普通对话；
3. 助手**非 Harness** 装配（`pet/assistant/turn.py` 用的那个函数）照旧渲染产品侧那份
   ——分流点必须落在"这一轮是不是 Harness 回合"上，不是把 `prompt.py` 一刀砍掉。

单源计数用例里的 Harness 段是格式替身（`_harness_side_line`），不验证 Rust 的
实际渲染；角色域补充另用真实 `pet-harness` + 临时 store 验证读取和 revision 更新。
N07 追加：仅查询命中的 assistant 角色域可补充，排除共享域同文，不重放温层纪要。
"""
from __future__ import annotations

from datetime import datetime

import pytest

#: 一条只可能来自本用例构造的 user 域事实（断言按它计数，不按措辞）。
S = "记忆单源校验-南回归线上的蓝鲸-7Q2"

_NOW = datetime(2026, 11, 17, 10, 30, tzinfo=datetime.now().astimezone().tzinfo)


class _Config:
    """`harness_context.build` 读配置的最小面（只用 `get` + 记忆落点那两个属性）。"""

    def __init__(self, root):
        self.dir = str(root / "config")
        self.instance_id = ""
        self._values = {
            "assistant_persona": "你是肥鱼，说话直接。",
            "chat_memory_enabled": True,
            "chat_auto_compact": True,
            "chat_agent_write_root": "",
        }

    def get(self, key, default=None):
        return self._values.get(key, default)


class _Session:
    """一条助手会话（Harness 回合装配只需要这四个字段）。"""

    def __init__(self):
        from pet.assistant import session as session_view

        self.session_id = "single-source-session"
        self.character_id = session_view.character_id()
        self.messages = ()
        self.summary = {}


class _Settings:
    """`PromptBuilder` 需要的最小设置面（与 `test_chat_compaction.py` 同一做法）。"""

    default_system_prompt = "你是一只可爱的桌面宠物。"
    history_message_limit = 40
    history_char_limit = 24000


def _harness_side_line(entries):
    """Harness 自己那一段的**格式替身**（`memory_inject.rs:183-208`）。

    真渲染器要有 `pet-harness` 二进制与真 store 才跑得到；这里复制的是格式串，
    条目事实来自真 `ChatMemory.load()`。只渲染 user 域（Harness 恒查的那一层），
    因为本用例要数的是 user 域事实的出现次数。
    """
    lines: list[str] = []
    for entry in entries:
        if str(entry.get("layer") or "") != "user":
            continue
        observed = str(entry.get("observed_at") or entry.get("updated_at") or "")
        lines.append(
            "[user/{kind}] {text} (id {ident}, revision {revision}, observed {observed},"
            " source: {origin})".format(
                kind=str(entry.get("kind") or "fact"),
                text=str(entry.get("text") or ""),
                ident=str(entry.get("id") or ""),
                revision=int(entry.get("revision") or 1),
                observed=observed,
                origin=str(entry.get("origin") or "explicit_user"),
            ))
    return "\n".join(lines)


def _assistant_memory(config):
    from pet.chat.memory import ChatMemory
    from pet.assistant import session as session_view

    return ChatMemory(session_view.memory_path_for(config))


# ------------------------------------------------- 1. Harness 回合：只有一份
def test_a_harness_round_injects_a_user_fact_only_once(tmp_path):
    """Harness 回合的 system 事实里，S 出现**一次**（Harness 那份）。"""
    from pet.assistant import harness_context as context_mod

    config = _Config(tmp_path)
    memory = _assistant_memory(config)
    memory.add(S, layer="user")

    context = context_mod.build(config, session=_Session(), user_text="把那件事办完", now=_NOW)

    harness_side = _harness_side_line(memory.load())
    # 先证明"替身那一份确实在"：不然下面的 count==1 可能只是两边都没注入。
    assert harness_side.count(S) == 1, harness_side

    system_parts = harness_side + "\n\n" + context.system
    assert system_parts.count(S) == 1, (
        "同一条 user 域事实在这个 Harness 回合的 system 里出现了 "
        f"{system_parts.count(S)} 次（产品侧仍在自己注入一份）:\n{system_parts}")
    # 产品侧那一段（`memoryChars`）在 Harness 回合里是空的：注入权在 Harness。
    assert context.structured["memoryChars"] == 0, context.system


def test_the_harness_round_does_not_even_read_the_product_memory(tmp_path):
    """Harness 回合连产品侧那份记忆都不生成（不是"生成了再丢掉"）。"""
    from pet.assistant import harness_context as context_mod
    from pet.chat import memory as memory_mod

    config = _Config(tmp_path)
    memory = _assistant_memory(config)
    memory.add(S, layer="user")

    calls: list[str] = []
    real = memory_mod.memory_payload

    def _spy(mem, enabled, **kwargs):
        calls.append(str(getattr(mem, "path", "")))
        return real(mem, enabled, **kwargs)

    memory_mod.memory_payload = _spy
    try:
        context = context_mod.build(config, session=_Session(), user_text="把事办完", now=_NOW)
    finally:
        memory_mod.memory_payload = real

    assert calls == [], f"Harness 回合仍然去产品侧读了一遍记忆: {calls}"
    assert S not in context.system, context.system


# ------------------------------------------------- 2. 普通 AI 对话：一位不变
def test_ordinary_ai_chat_still_injects_the_product_memory(tmp_path):
    """非 Harness 的普通 AI 对话照旧注入产品侧那份，来源仍是 `ChatMemory`。"""
    from pet.chat.memory import ChatMemory, memory_payload
    from pet.chat.prompt import PromptBuilder

    path = tmp_path / "chat-memory.json"
    memory = ChatMemory(path)
    memory.add(S, layer="user")
    payload = memory_payload(memory, True)

    # 来源判据：这一段是 `ChatMemory` 渲染出来的（不是别处抄来的）。
    assert payload.session_key == str(path)
    assert S in payload.text, payload.text

    system = PromptBuilder().build_messages(
        _Settings(), "shenshen", [], "今天做什么", now=_NOW,
        memory_payload=payload,
    )[0]["content"]
    assert system.count(S) == 1, system


# ------------------------------------------------- 3. 助手非 Harness 装配：一位不变
def test_the_non_harness_assistant_assembly_still_renders_the_memory(tmp_path):
    """`pet/assistant/turn.py` 用的那个装配函数照旧渲染产品侧记忆。"""
    from pet.assistant.prompt import build_assistant_messages
    from pet.chat.memory import ChatMemory, memory_payload

    memory = ChatMemory(tmp_path / "assistant-memory.json")
    memory.add(S, layer="user")
    messages = build_assistant_messages(
        user_text="继续", persona_raw="", memory_payload=memory_payload(memory, True),
        now=_NOW,
    )
    system = messages[0]["content"]
    assert system.count(S) == 1, system


def _bound_service(monkeypatch):
    from pet.chat import memory_binding
    from tests.helpers.memory_service_fake import FakeMemoryService

    service = FakeMemoryService()
    monkeypatch.setattr(memory_binding, "_provider", lambda: service)
    return service


def _remember(service, text, scope, scope_id):
    from pet.chat.memory_client import MemoryDraft

    return service.mutate(operation="add", draft=MemoryDraft(
        scope=scope, scope_id=scope_id, kind="fact", text=text,
        origin="explicit_user",
    )).entry


def test_harness_recall_preserves_persona_without_shared_duplicates(tmp_path, monkeypatch):
    from pet.assistant import harness_context, harness_session

    service = _bound_service(monkeypatch)
    session = _Session()
    _remember(service, S, "user", service.user_profile_id)
    _remember(service, S, "persona", "assistant")
    persona = _remember(service, "蓝鲸项目使用紫色试验台", "persona", "assistant")
    current = _remember(service, "蓝鲸项目本轮测试声纳", "session",
                        harness_session.session_token(session.session_id))
    _remember(service, "蓝鲸项目别的角色秘密", "persona", "shenshen")
    _remember(service, "蓝鲸项目别的会话秘密", "session", "session:other")
    context = harness_context.build(_Config(tmp_path), session=session,
                                    user_text="蓝鲸项目", now=_NOW)
    assert "【本轮相关记忆】" in context.system
    assert persona.text in context.system
    assert current.text not in context.system
    assert f"{persona.id}@{persona.revision}" in context.system
    assert "persona/assistant" in context.system
    assert "origin=explicit_user" in context.system
    assert "别的角色秘密" not in context.text
    assert "别的会话秘密" not in context.text
    assert S not in context.text
    assert (f"[user/fact] {S}\n" + context.system).count(S) == 1
    assert context.structured["memoryChars"] == 0


def test_harness_recall_is_query_driven_and_disabled_with_memory(tmp_path, monkeypatch):
    from pet.assistant import harness_context

    service = _bound_service(monkeypatch)
    text = "蓝鲸项目使用紫色试验台"
    _remember(service, text, "persona", "assistant")
    config = _Config(tmp_path)
    for query in ("", "火山登山装备"):
        context = harness_context.build(config, session=_Session(), user_text=query, now=_NOW)
        assert text not in context.text
        assert "【本轮相关记忆】" not in context.text
    service.calls.clear()
    config._values["chat_memory_enabled"] = False
    context = harness_context.build(config, session=_Session(), user_text="蓝鲸项目", now=_NOW)
    assert text not in context.text
    assert service.calls == []


def test_harness_does_not_restore_lossy_warm_digest(tmp_path):
    from pet.assistant import harness_context
    from pet.chat.memory_digest import DigestStore, build_digests

    config = _Config(tmp_path)
    memory = _assistant_memory(config)
    memory.add(S, layer="user")
    records = build_digests([{
        "session_id": "digest-test", "message_id": "message-test", "role": "user",
        "created_at": _NOW.isoformat(), "content": S,
    }], now=_NOW)
    DigestStore(memory.path.parent).save(records)
    context = harness_context.build(config, session=_Session(), user_text="继续", now=_NOW)
    assert "【近期纪要】" not in context.text
    assert S not in context.text


def test_harness_recall_uses_real_store_and_reports_revision(tmp_path, monkeypatch):
    from tests.test_harness_client_support import harness_binary

    if harness_binary() is None:
        pytest.skip("pet-harness is not built on this machine")
    from pet.assistant import harness_context
    from pet.chat import memory_binding, memory_client as mc
    from pet.harness_client import HarnessClient, locate_pet_harness
    from tests.test_harness_client_support import isolated, write_script

    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        client = HarnessClient.open_stdio(
            str(tmp_path / "store"), binary=str(locate_pet_harness()),
            script=str(write_script(tmp_path, [])), profile_id="profile:single-source", workspace=str(workspace), approval="deny")
        try:
            service = mc.HarnessMemoryService(client)
            monkeypatch.setattr(memory_binding, "_provider", lambda: service)
            config = _Config(tmp_path)
            config._values["chat_agent_write_root"] = str(workspace)
            shared = _remember(service, S, "user", "ignored-by-authority")
            _remember(service, S, "persona", "assistant")
            persona = _remember(service, "蓝鲸项目使用紫色试验台", "persona", "assistant")
            context = harness_context.build(config, session=_Session(), user_text="蓝鲸项目", now=_NOW)
            assert persona.text in context.system
            assert f"{persona.id}@1" in context.system
            assert S not in context.text
            revised = service.mutate(
                operation="revise", entry_id=persona.id, expected_revision=persona.revision,
                draft=mc.MemoryDraft(scope="persona", scope_id="assistant", kind="fact",
                                     text="蓝鲸项目使用绿色试验台", origin="explicit_user"))
            assert revised.committed
            second = harness_context.build(config, session=_Session(), user_text="蓝鲸项目", now=_NOW)
            assert persona.text not in second.text
            assert revised.entry.text in second.system
            assert f"{persona.id}@2" in second.system
            assert (shared.text + second.system).count(S) == 1
        finally:
            client.close()


def test_harness_recall_excludes_workspace_duplicates_and_stale_mark_is_preserved(tmp_path, monkeypatch):
    from pet.assistant import harness_context, harness_session

    service = _bound_service(monkeypatch)
    config = _Config(tmp_path)
    workspace_id = harness_session.workspace_identity_args(config)[1]
    duplicate = "蓝鲸项目使用紫色试验台"
    _remember(service, duplicate, "workspace", workspace_id)
    _remember(service, duplicate, "persona", "assistant")
    private = _remember(service, "蓝鲸项目使用绿色声纳", "persona", "assistant")
    service.rows[private.id]["review"] = "stale"
    context = harness_context.build(config, session=_Session(), user_text="蓝鲸项目", now=_NOW)
    assert duplicate not in context.text
    assert private.text in context.system
    assert "review=stale" in context.system
    assert "待复核" in context.system
    from pet.assistant.prompt import time_context

    assert context.system.endswith(time_context((), _NOW))


def test_harness_recall_never_falls_back_to_legacy_file(tmp_path, monkeypatch):
    from pet.assistant import harness_context
    from pet.chat import memory_binding

    config = _Config(tmp_path)
    memory = _assistant_memory(config)
    text = "蓝鲸项目使用紫色试验台"
    memory.add(text, layer="fact")
    monkeypatch.setattr(memory_binding, "_provider", None)
    context = harness_context.build(config, session=_Session(), user_text="蓝鲸项目", now=_NOW)
    assert text not in context.text


def test_harness_recall_distinguishes_failed_and_truncated_reads(tmp_path, monkeypatch):
    from pet.assistant import harness_context

    service = _bound_service(monkeypatch)
    _remember(service, "蓝鲸项目使用紫色试验台", "persona", "assistant")
    config = _Config(tmp_path)
    service.offline = True
    context = harness_context.build(config, session=_Session(), user_text="蓝鲸项目", now=_NOW)
    assert "【相关记忆不可用】" in context.system
    assert "紫色试验台" not in context.text
    service.offline = False
    for index in range(501):
        _remember(service, f"共享条目 {index}", "user", service.user_profile_id)
    context = harness_context.build(config, session=_Session(), user_text="蓝鲸项目", now=_NOW)
    assert "【相关记忆读取不完整】" in context.system
    assert "紫色试验台" not in context.text


def test_harness_persona_preference_is_recalled_only_for_matching_query(tmp_path, monkeypatch):
    from pet.assistant import harness_context
    from pet.chat.memory_client import MemoryDraft

    service = _bound_service(monkeypatch)
    row = service.mutate(operation="add", draft=MemoryDraft(
        scope="persona", scope_id="assistant", kind="preference",
        text="蓝鲸项目回答先列风险", origin="explicit_user")).entry
    context = harness_context.build(_Config(tmp_path), user_text="蓝鲸项目", now=_NOW)
    assert row.text in context.system
    unrelated = harness_context.build(_Config(tmp_path), user_text="火山登山装备", now=_NOW)
    assert row.text not in unrelated.system
