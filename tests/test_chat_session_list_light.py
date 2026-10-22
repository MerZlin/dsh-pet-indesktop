# -*- coding: utf-8 -*-
"""4.4.1 会话列表轻量索引回归。

背景（性能缺陷）：``SessionStore.list()`` 把该角色所有会话 JSON 全量反序列化，
首开对话窗又会走两遍（``_get_session`` + ``_refresh_sessions``），40 个会话实测
1474ms / +24.8MB，且 quick_chat 走同一条路径。

修法：列表只读元信息（``list_meta()``），"挑最近一条"只整份加载命中的那一条
（``latest()``）。这里的断言全部是确定性的解析计数/内容比对，不用耗时阈值赌
CI 时序（慢 runner 上耗时断言必然 flaky，也会掩盖真实回归）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pet.chat import models as chat_models
from pet.chat import session_store as ss
from pet.chat.models import ChatMessage
from pet.chat.utils import _short_title

CHARACTER = "shenshen"


@pytest.fixture()
def store(tmp_path):
    yield ss.SessionStore(tmp_path), tmp_path
    ss.close_all_writers()


def _seed(store, count: int = 40, messages: int = 12) -> list[str]:
    """写入 count 个会话（每个 messages 条长消息），返回按 updated_at 倒序的 id。"""
    body = "这是一段足够长的助手回复内容，用来撑大消息体。" * 4
    for index in range(count):
        session = store.create(CHARACTER, "p1", "sys")
        session.session_id = f"s{index:03d}"
        session.messages.append(ChatMessage("user", f"第{index}个会话的开场白"))
        for turn in range(messages):
            session.messages.append(ChatMessage("assistant", f"[{turn}]{body}"))
        store.save(session)
    assert store.flush() is True
    return [meta.session_id for meta in store.list_meta(CHARACTER)]


def _count_message_parses(monkeypatch) -> list[dict]:
    """统计 ChatMessage.from_dict 的调用——它只在消息体被反序列化时发生。"""
    calls: list[dict] = []
    original = chat_models.ChatMessage.from_dict.__func__

    def counting(cls, raw):
        calls.append(raw)
        return original(cls, raw)

    monkeypatch.setattr(chat_models.ChatMessage, "from_dict", classmethod(counting))
    return calls


def test_list_meta_does_not_deserialize_message_bodies(store, monkeypatch):
    """列表路径一条消息都不解析（旧实现是 40×13 = 520 次）。"""
    st, _ = store
    _seed(st, count=40, messages=12)
    calls = _count_message_parses(monkeypatch)
    metas = st.list_meta(CHARACTER)
    assert len(metas) == 40
    assert calls == []


def test_latest_deserializes_only_the_newest_session(store, monkeypatch):
    """``latest()`` 只整份加载命中的那一条（旧实现 list()[0] 会加载全部 40 条）。"""
    st, _ = store
    newest = _seed(st, count=40, messages=12)[0]
    calls = _count_message_parses(monkeypatch)
    session = st.latest(CHARACTER)
    assert session is not None and session.session_id == newest
    assert len(session.messages) == 13
    assert len(calls) == 13


def test_list_meta_matches_full_list_content(store):
    """40+ 会话：id / 顺序 / 标题（含预览回退）/ 置顶 与全量列表逐项一致。"""
    st, _ = store
    _seed(st, count=42, messages=3)
    # 一条置顶 + 一条自定义标题，覆盖标题与分组的两条分支
    pinned = st.load("s007", CHARACTER)
    pinned.pinned = True
    pinned.custom_title = "被置顶的会话"
    st.save(pinned)
    titled = st.load("s011", CHARACTER)
    titled.custom_title = "自定义题"
    st.save(titled)
    assert st.flush() is True

    metas = st.list_meta(CHARACTER)
    full = st.list(CHARACTER)
    assert [meta.session_id for meta in metas] == [session.session_id for session in full]
    assert [meta.pinned for meta in metas] == [session.pinned for session in full]
    assert [_short_title(meta) for meta in metas] == [_short_title(session) for session in full]
    assert len(metas) == 42
    by_id = {meta.session_id: meta for meta in metas}
    assert by_id["s007"].custom_title == "被置顶的会话"
    assert by_id["s007"].pinned is True
    # 没有自定义标题的：标题来自第一条 user 消息（预览），与全量解析同字同截断
    assert _short_title(by_id["s003"]) == "第3个会话的开场白"


def test_list_meta_keeps_pending_semantics(store):
    """未落盘的保存/删除在轻量列表里同样立即生效（read-your-writes）。"""
    st, _ = store
    _seed(st, count=3, messages=2)
    session = st.load("s001", CHARACTER)
    session.custom_title = "还没落盘"
    st.save(session)  # 不 flush
    fresh = st.create(CHARACTER, "p1", "sys")
    fresh.session_id = "brand-new"
    fresh.messages.append(ChatMessage("user", "新会话第一句"))
    st.save(fresh)  # 不 flush：pending 里才有这条
    st.delete(st.load("s002", CHARACTER))  # 不 flush

    metas = {meta.session_id: meta for meta in st.list_meta(CHARACTER)}
    assert metas["s001"].custom_title == "还没落盘"
    assert metas["brand-new"].preview == "新会话第一句"
    assert "s002" not in metas


def test_list_meta_skips_memory_file_and_corrupt_sessions(store):
    """memory.json 与损坏会话都不算会话（且列表是只读路径，不改名文件）。"""
    st, tmp = store
    _seed(st, count=2, messages=1)
    folder = tmp / "sessions" / CHARACTER
    (folder / "memory.json").write_text(json.dumps({"version": 1, "entries": []}), "utf-8")
    bad = folder / "bad.json"
    bad.write_text("{oops", "utf-8")

    metas = st.list_meta(CHARACTER)
    assert {meta.session_id for meta in metas} == {"s000", "s001"}
    assert bad.is_file()  # 只读路径不落隔离改名（load() 的既有行为不变）
    assert st.load("bad", CHARACTER) is None
    assert list(folder.glob("*.corrupt-*.json"))


def test_list_meta_falls_back_for_unusual_key_order(store, tmp_path):
    """手改/旧格式（"messages" 不在最后、键顺序不同）仍能列出正确内容。"""
    st, tmp = store
    folder = tmp / "sessions" / CHARACTER
    folder.mkdir(parents=True, exist_ok=True)
    payload = {
        "messages": [{"role": "user", "content": "先写消息体的旧文件"}],
        "updated_at": "2026-10-01T08:00:00+00:00",
        "created_at": "2026-10-01T07:59:00+00:00",
        "session_id": "old-shape",
        "character_id": CHARACTER,
        "provider_id": "p1",
        "system_prompt": "sys",
        "title": "",
        "pinned": False,
    }
    (folder / "old-shape.json").write_text(json.dumps(payload, indent=2), "utf-8")

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["old-shape"]
    assert _short_title(metas[0]) == "先写消息体的旧文件"


def test_chat_window_first_open_parses_only_the_opened_session(tmp_path, monkeypatch):
    """首开对话窗（modern 与 quick_chat 同路径）只解析被打开的那一条会话。"""
    from PySide6.QtWidgets import QApplication

    from pet.config import Config
    from pet.chat.widgets import ChatWindow

    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    store = ss.SessionStore(config.dir)
    newest = _seed(store, count=40, messages=12)[0]

    calls = _count_message_parses(monkeypatch)
    window = ChatWindow(config, CHARACTER)
    window._refresh_sessions()  # 侧边栏刷新：轻量列表，不解析任何消息
    assert window.session.session_id == newest
    window.close()
    app.processEvents()
    assert len(calls) == 13  # 只有被打开的那一条（旧实现 40×13 = 520）


def test_sync_look_to_chat_appends_to_newest_session(tmp_path):
    """无聊天窗时的识屏同步（app.py 调用点）仍写进最近一条会话，不新建。"""
    from pet.app import PetInstance
    from pet.config import Config

    config = Config(tmp_path)
    store = ss.SessionStore(config.dir)
    existing = store.create(CHARACTER, "p1", "sys")
    existing.messages.append(ChatMessage("user", "旧会话"))
    store.save(existing)
    assert store.flush() is True

    class _Host:
        enable_chat = True
        chat_window = None

        def __init__(self, cfg):
            self.config = cfg

        def _identity_config(self):
            return {"character": CHARACTER}

    PetInstance.sync_look_to_chat(_Host(config), "[看看屏幕] q", "识屏答复")
    assert store.flush() is True

    metas = store.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == [existing.session_id]
    reloaded = store.load(existing.session_id, CHARACTER)
    assert [message.content for message in reloaded.messages] == [
        "旧会话", "[看看屏幕] q", "识屏答复",
    ]


def test_list_meta_recovers_preview_beyond_scan_budget(store, tmp_path):
    """第一条 user 消息远在预览扫描预算之后：回退整份解析，标题不退化。"""
    st, tmp = store
    folder = tmp / "sessions" / CHARACTER
    folder.mkdir(parents=True, exist_ok=True)
    messages = [{"role": "assistant", "content": "x" * 2000} for _ in range(100)]
    messages.append({"role": "user", "content": "排在很后面的开场白"})
    (folder / "deep.json").write_text(json.dumps({
        "session_id": "deep", "character_id": CHARACTER, "provider_id": "p1",
        "system_prompt": "sys", "created_at": "2026-10-02T01:00:00+00:00",
        "updated_at": "2026-10-02T01:00:00+00:00", "title": "", "pinned": False,
        "messages": messages,
    }, ensure_ascii=False, indent=2), "utf-8")

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["deep"]
    assert metas[0].preview == "排在很后面的开场白"
    assert _short_title(metas[0]) == _short_title(st.load("deep", CHARACTER))
