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
import threading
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


def test_list_meta_skips_memory_file_and_isolates_corrupt_sessions(store):
    """memory.json 不是会话；损坏会话按旧 ``list()`` 的规矩改名隔离后从列表消失。"""
    st, tmp = store
    _seed(st, count=2, messages=1)
    folder = tmp / "sessions" / CHARACTER
    (folder / "memory.json").write_text(json.dumps({"version": 1, "entries": []}), "utf-8")
    bad = folder / "bad.json"
    bad.write_text("{oops", "utf-8")

    metas = st.list_meta(CHARACTER)
    assert {meta.session_id for meta in metas} == {"s000", "s001"}
    # 旧 list() 经 load() 就会隔离损坏文件（list_meta 现在是同一条列表缝），
    # 记忆文件不能因为同名目录被扫到就被改名。
    assert bad.is_file() is False
    assert list(folder.glob("bad.corrupt-*.json"))
    assert (folder / "memory.json").is_file()
    assert st.load("bad", CHARACTER) is None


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


def _write_session_file(folder: Path, stem: str, payload: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{stem}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")


def _file_payload(stem: str, messages: list[dict], *, updated_at: str, **extra) -> dict:
    payload = {
        "session_id": stem, "character_id": CHARACTER, "provider_id": "p1",
        "system_prompt": "sys", "created_at": updated_at, "updated_at": updated_at,
        "title": "", "pinned": False, "messages": messages,
    }
    payload.update(extra)
    return payload


def test_list_meta_does_not_touch_disk_for_pending_paths(store, monkeypatch):
    """pending 已覆盖（保存/删除）的路径一个字节都不读磁盘。

    读磁盘既会拿到旧内容（pending 才是最新真相），又会在 Windows 上留下
    「读句柄持有期间后台 unlink/替换」的竞态（WinError 32，批量删会话间歇红）。
    """
    st, _ = store
    _seed(st, count=2, messages=1)
    kept = st.load("s001", CHARACTER)
    kept.custom_title = "未落盘的保存"
    st.save(kept)  # pending 保存，不 flush
    assert st.delete(st.load("s000", CHARACTER))  # pending 删除，不 flush

    read: list[str] = []
    original = ss._read_meta

    def tracking(path, character_id):
        read.append(path.name)
        return original(path, character_id)

    monkeypatch.setattr(ss, "_read_meta", tracking)
    metas = st.list_meta(CHARACTER)
    assert read == []  # 两条路径都在 pending 里
    assert [meta.session_id for meta in metas] == ["s001"]
    assert metas[0].custom_title == "未落盘的保存"


def test_list_meta_pending_wins_over_disk_read_that_races_completion(store, monkeypatch):
    """「读完旧文件后 pending 才落盘完成」的窗口里，列表必须仍给 pending 的内容。

    旧实现先读磁盘再取 pending 快照：磁盘读到旧字节、快照又被落盘完成清空，
    两边都看不到新内容——列表给出旧标题而 ``load()`` 已是新标题。
    """
    st, _ = store
    _seed(st, count=1, messages=1)
    session = st.load("s000", CHARACTER)
    session.custom_title = "未落盘的标题"
    st.save(session)  # pending，不 flush

    def racy(path, character_id):
        stale = path.read_bytes()  # 先读磁盘（旧内容）
        st.flush()  # 读完之后 pending 才落盘完成
        return ss._meta_from_raw(stale, path.stem, character_id)

    monkeypatch.setattr(ss, "_read_meta", racy)
    metas = st.list_meta(CHARACTER)
    assert metas[0].custom_title == "未落盘的标题"
    assert st.load("s000", CHARACTER).custom_title == "未落盘的标题"


def test_list_meta_falls_back_when_keys_follow_the_messages_array(store, tmp_path):
    """合法 JSON 但非 ``to_dict`` 键序（title/pinned 排在消息数组之后）不许丢元信息。"""
    st, tmp = store
    folder = tmp / "sessions" / CHARACTER
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "tail-keys.json").write_text(json.dumps({
        "session_id": "tail-keys", "character_id": CHARACTER, "provider_id": "p1",
        "system_prompt": "sys", "created_at": "2026-10-01T07:00:00+00:00",
        "updated_at": "2026-10-01T08:00:00+00:00",
        "messages": [{"role": "user", "content": "排在键序异常文件里的开场白"}],
        "title": "自定义题（排在消息后面）",
        "pinned": True,
    }, ensure_ascii=False, indent=2), "utf-8")

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["tail-keys"]
    assert metas[0].custom_title == "自定义题（排在消息后面）"
    assert metas[0].pinned is True
    assert _short_title(metas[0]) == _short_title(st.load("tail-keys", CHARACTER))


def test_list_meta_isolates_unclosed_and_appended_garbage_sessions(store, tmp_path):
    """尾部缺闭合/追加非法字节的损坏文件：列表里不出现，并按旧规矩隔离。"""
    st, tmp = store
    _seed(st, count=1, messages=2)
    folder = tmp / "sessions" / CHARACTER
    good = (folder / "s000.json").read_text("utf-8")
    (folder / "truncated.json").write_text(good[:-25], "utf-8")
    (folder / "appended.json").write_text(good + "\n???", "utf-8")

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["s000"]
    for stem in ("truncated", "appended"):
        assert (folder / f"{stem}.json").exists() is False
        assert list(folder.glob(f"{stem}.corrupt-*.json"))


def test_list_meta_isolates_non_utf8_session_files(store, tmp_path):
    """非法 UTF-8（UnicodeDecodeError）按损坏文件处理：不抛异常、不列出、隔离。"""
    st, tmp = store
    _seed(st, count=1, messages=1)
    folder = tmp / "sessions" / CHARACTER
    raw = (folder / "s000.json").read_bytes()
    (folder / "bad-bytes.json").write_bytes(raw.replace("开场白".encode(), b"\xff\xfe"))

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["s000"]
    assert (folder / "bad-bytes.json").exists() is False
    assert list(folder.glob("bad-bytes.corrupt-*.json"))


def test_list_meta_preview_matches_message_from_dict_tolerance(store, tmp_path):
    """缺 role / content 非字符串的旧格式：预览容错与 ``ChatMessage.from_dict`` 一致。"""
    st, tmp = store
    folder = tmp / "sessions" / CHARACTER
    _write_session_file(folder, "no-role", _file_payload(
        "no-role", [{"content": "缺 role 的开场白"}],
        updated_at="2026-10-02T08:00:00+00:00"))
    _write_session_file(folder, "num-content", _file_payload(
        "num-content", [{"role": "user", "content": 42}],
        updated_at="2026-10-01T08:00:00+00:00"))

    metas = {meta.session_id: meta for meta in st.list_meta(CHARACTER)}
    assert metas["no-role"].preview == "缺 role 的开场白"
    assert metas["num-content"].preview == "42"
    for session_id in ("no-role", "num-content"):
        assert _short_title(metas[session_id]) == _short_title(st.load(session_id, CHARACTER))


def _seed_three_sessions_for_sidebar(store) -> None:
    """置顶的旧会话 + 更新的未置顶会话 + 当前会话（三条，覆盖排序分叉）。"""
    pinned_old = store.create(CHARACTER, "p1", "sys")
    pinned_old.session_id = "pinned-old"
    pinned_old.custom_title = "置顶的旧会话"
    pinned_old.pinned = True
    pinned_old.updated_at = "2026-10-01T08:00:00+00:00"
    pinned_old.messages.append(ChatMessage("user", "置顶的旧会话正文"))
    store.save(pinned_old)
    recent = store.create(CHARACTER, "p1", "sys")
    recent.session_id = "recent-new"
    recent.updated_at = "2026-10-02T08:00:00+00:00"
    recent.messages.append(ChatMessage("user", "更新的会话正文"))
    store.save(recent)
    current = store.create(CHARACTER, "p1", "sys")
    current.session_id = "current-gone"
    current.updated_at = "2026-10-03T08:00:00+00:00"
    current.messages.append(ChatMessage("user", "当前会话正文"))
    store.save(current)
    assert store.flush() is True


def test_sidebar_highlight_and_loaded_session_agree_after_current_session_vanishes(tmp_path):
    """当前会话被外部删掉后，高亮那一行与实际加载的会话必须是同一条。

    列表按「置顶优先」排序、``latest()`` 只看 updated_at：较旧的置顶会话让两者
    分叉（高亮 pinned-old，实际加载 recent-new）。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    store = ss.SessionStore(config.dir)
    _seed_three_sessions_for_sidebar(store)

    window = ChatWindow(config, CHARACTER)
    window.select_session("current-gone")
    assert window.session.session_id == "current-gone"

    # 外部删除（另一个前端/文件被清掉）：本窗口没有任何 pending 记录
    (store.root / CHARACTER / "current-gone.json").unlink()
    window._refresh_sessions()

    item = window.session_list.item(window.session_list.currentRow())
    assert item is not None
    assert item.data(Qt.ItemDataRole.UserRole) == window.session.session_id == "pinned-old"
    assert [message.content for message in window.session.messages] == ["置顶的旧会话正文"]
    window.close()
    app.processEvents()


def test_legacy_combo_highlight_and_loaded_session_agree_after_current_session_vanishes(tmp_path):
    """legacy 下拉框同一条缝：高亮项与实际加载的会话同源。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    store = ss.SessionStore(config.dir)
    _seed_three_sessions_for_sidebar(store)

    window = LegacyChatWindow(config, CHARACTER)
    window.select_session("current-gone")
    assert window.session.session_id == "current-gone"

    (store.root / CHARACTER / "current-gone.json").unlink()
    window._refresh_sessions()

    highlighted = window.session_combo.itemData(window.session_combo.currentIndex())
    assert highlighted == window.session.session_id == "recent-new"
    assert [message.content for message in window.session.messages] == ["更新的会话正文"]
    window.close()
    app.processEvents()


def test_delete_survives_a_transiently_open_handle(store):
    """删除撞上瞬时占用（另一窗口在读/杀软扫描）时不许静默丢失。

    Windows 上别的线程只要还持有该文件句柄，``unlink`` 就 PermissionError
    （WinError 32/13）：旧实现这一次删除直接失败，下一次 ``load()`` 又把会话
    复活，列表里删掉的对话又回来了。落盘侧必须带界重试到占用结束。
    """
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.messages.append(ChatMessage("user", "将被删除的会话"))
    st.save(session)
    assert st.flush() is True
    path = st.root / CHARACTER / f"{session.session_id}.json"

    handle = path.open("rb")  # Windows：无 FILE_SHARE_DELETE，unlink 会 PermissionError
    release = threading.Timer(0.2, handle.close)  # 远短于落盘侧重试预算
    release.start()
    try:
        assert st.delete(session) is True
        assert st.flush(timeout=10) is True
    finally:
        release.cancel()
        handle.close()
    assert path.exists() is False
    assert st.load(session.session_id, CHARACTER) is None
