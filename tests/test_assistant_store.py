# -*- coding: utf-8 -*-
"""助手的会话 / 记忆命名空间（S1）。

钉住四件事：

1. **路径形状**：助手的一切落在 `sessions[-<instance>]/assistant/`，不另开存储根；
2. **写通道复用**：走 `SessionStore` / `ChatMemory`，不新造写盘通道（这里直接断言
   落盘形状与 `SessionStore` 的 sidecar 约定一致）；
3. **双向隔离**：助手与角色互相看不见对方的会话与记忆；
4. **不迁移**：角色记忆里有条目时，助手记忆仍然是空的（设计稿 §9.4「迁移：无」）。
"""

from __future__ import annotations

import time

from pet.assistant import session as asst
from pet.chat.memory import ChatMemory, memory_path
from pet.chat.models import ChatMessage, ChatSession
from pet.chat.session_store import SessionStore


class _Cfg:
    """最小 Config 替身：助手视图只读这两个属性。"""

    def __init__(self, base, instance_id=""):
        self.dir = str(base)
        self.instance_id = str(instance_id)


def _cfg(tmp_path, instance_id=""):
    return _Cfg(tmp_path, instance_id)


# ------------------------------------------------------------------ 路径形状
def test_character_id_is_the_namespace_constant():
    from pet.assistant import namespace as ns

    assert asst.character_id() == ns.ASSISTANT_NAMESPACE


def test_store_and_memory_live_under_the_assistant_namespace(tmp_path):
    cfg = _cfg(tmp_path, "slot-1")

    store = asst.store(cfg)
    assert isinstance(store, SessionStore)
    assert store.root == tmp_path / "sessions-slot-1"
    assert store._path(asst.character_id(), "abc") == (
        tmp_path / "sessions-slot-1" / "assistant" / "abc.json")

    mpath = asst.memory_path_for(cfg)
    assert mpath == tmp_path / "sessions-slot-1" / "assistant" / "memory.json"
    # 与角色记忆同一个公式，只是 character_id 不同（不另开存储根）
    assert mpath == memory_path(cfg.dir, cfg.instance_id, asst.character_id())


def test_default_instance_has_no_suffix(tmp_path):
    cfg = _cfg(tmp_path)
    assert asst.store(cfg).root == tmp_path / "sessions"
    assert asst.memory_path_for(cfg).parent == tmp_path / "sessions" / "assistant"


# ------------------------------------------------------------------ 写通道复用
def test_saving_an_assistant_session_writes_into_the_namespace(tmp_path):
    cfg = _cfg(tmp_path)
    store = asst.store(cfg)
    session = asst.new_session(cfg, provider_id="p1", system_prompt="人设")
    session.messages = [
        ChatMessage("user", "帮我看看这周的下载"),
        ChatMessage("assistant", "好，我看一下"),
    ]
    assert store.save(session) is True
    store.flush()

    path = tmp_path / "sessions" / "assistant" / f"{session.session_id}.json"
    assert path.is_file()
    # sidecar 是 SessionStore 的既有约定（列表走轻量元信息），助手不另造
    assert path.with_name(path.stem + ".meta").is_file()
    loaded = store.load(session.session_id, asst.character_id())
    assert loaded is not None
    assert [m.content for m in loaded.messages] == ["帮我看看这周的下载", "好，我看一下"]


def test_new_session_carries_the_namespace_as_character_id(tmp_path):
    cfg = _cfg(tmp_path)
    session = asst.new_session(cfg, provider_id="p", system_prompt="s")
    assert isinstance(session, ChatSession)
    assert session.character_id == asst.character_id()


# ------------------------------------------------------------------ 双向隔离
def test_assistant_and_character_namespaces_are_isolated(tmp_path):
    cfg = _cfg(tmp_path)
    char = "shenshen"

    asst.memory(cfg).add("助手这边记的：周五交报告")
    ChatMemory(memory_path(cfg.dir, cfg.instance_id, char)).add("角色这边记的：主人喜欢茉莉")

    assistant_texts = [e["text"] for e in asst.memory(cfg).load()]
    character_texts = [e["text"] for e in ChatMemory(
        memory_path(cfg.dir, cfg.instance_id, char)).load()]

    assert assistant_texts == ["助手这边记的：周五交报告"]
    assert character_texts == ["角色这边记的：主人喜欢茉莉"]
    assert not set(assistant_texts) & set(character_texts)


def test_assistant_sessions_do_not_show_up_in_the_character_list(tmp_path):
    cfg = _cfg(tmp_path)
    store = asst.store(cfg)
    session = asst.new_session(cfg, provider_id="p", system_prompt="s")
    session.messages = [ChatMessage("user", "x")]
    store.save(session)
    store.flush()

    assert [m.session_id for m in store.list_meta(asst.character_id())] == [session.session_id]
    assert store.list_meta("shenshen") == []


# ------------------------------------------------------------------ 目录快照不变
def _snapshot(folder):
    if not folder.exists():
        return {}
    return {
        p: (p.stat().st_size, p.stat().st_mtime_ns)
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def test_writing_assistant_state_leaves_role_dirs_untouched(tmp_path):
    cfg = _cfg(tmp_path)
    char = "shenshen"
    role_store = SessionStore(cfg.dir, cfg.instance_id)
    role_session = role_store.create(char, "p", "角色人设")
    role_session.messages = [ChatMessage("user", "原有对话")]
    role_store.save(role_session)
    role_store.flush()
    ChatMemory(memory_path(cfg.dir, cfg.instance_id, char)).add("原有记忆")
    time.sleep(0.01)  # 让 mtime 有可分辨的起点（快照比对只比"变没变"）

    before = _snapshot(tmp_path / "sessions" / char)

    store = asst.store(cfg)
    session = asst.new_session(cfg, provider_id="p", system_prompt="助手人设")
    session.messages = [ChatMessage("user", "助手干活"), ChatMessage("assistant", "做完了")]
    store.save(session)
    store.flush()
    asst.memory(cfg).add("助手记忆一条")

    after = _snapshot(tmp_path / "sessions" / char)
    assert after == before, "助手写入不得改动角色目录下的任何文件"


# ------------------------------------------------------------------ 不迁移
def test_role_memory_is_not_migrated_into_the_assistant(tmp_path):
    cfg = _cfg(tmp_path)
    ChatMemory(memory_path(cfg.dir, cfg.instance_id, "shenshen")).add("角色的旧记忆")

    assert asst.memory(cfg).load() == []
    assert asst.memory_path_for(cfg).is_file() is False


# ------------------------------------------------------------------ 会话文件
def test_has_session_file_follows_the_disk(tmp_path):
    """「有没有文件」只认磁盘：没落盘的新会话不许被当成有路径（复制路径要靠它）。"""
    cfg = _cfg(tmp_path)
    store = asst.store(cfg)
    session = asst.new_session(cfg, provider_id="p", system_prompt="s")

    assert asst.has_session_file(cfg, session.session_id) is False
    assert asst.has_session_file(cfg, "") is False

    store.save(session)
    store.flush()
    assert asst.has_session_file(cfg, session.session_id) is True
    assert asst.session_path(cfg, session.session_id).name == f"{session.session_id}.json"

    store.delete(session)
    store.flush()
    assert asst.has_session_file(cfg, session.session_id) is False
