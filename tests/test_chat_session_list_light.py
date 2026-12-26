# -*- coding: utf-8 -*-
"""4.4.1 会话列表轻量索引（sidecar）回归。

背景（性能缺陷）：``SessionStore.list()`` 把该角色所有会话 JSON 全量反序列化，
首开对话窗又会走两遍（``_get_session`` + ``_refresh_sessions``），40 个会话实测
1474ms / +24.8MB，quick_chat 走同一条路径。

修法（4.4.1 定稿）：会话旁边挂一个机器生成的小文件 ``<id>.meta``（后缀不带 ``.json``），保存/追加
时与会话文件**成对提交**、删除时成对删除；``list_meta()`` 只读 sidecar，一条消息
都不反序列化。缺 sidecar 的旧会话整份解析一次并补写（自愈迁移），sidecar 损坏
（解析失败/缺必需字段）同样回退整份解析再补写。

sidecar 后缀为什么是 ``.meta`` 而不是 ``.meta.json``：``.meta.json`` 落进
``*.json`` 命名空间，4.4.0 回退后的 ``list()`` 把目录里每个 ``*.json`` 当会话，
侧栏就多出一行空会话（幻影行），在幻影行里发消息还会覆盖真实会话文件（probe4
实测）。上一版留下的旧名字由 ``list_meta`` 就地面名迁移；会话没了的孤儿 sidecar
顺手删掉。

sidecar 陈旧性有判据：快路径要求 sidecar 的 ``st_mtime_ns >= 会话 json 的``（同一
批写入 json 在前、sidecar 在后，正常恒成立）。瞬时写失败/崩溃半截/手改 json 留下
的旧 sidecar 因此不会被永久采信——不成立就按「没有 sidecar」整份解析并补写
（probe5 实测的「永久陈旧」现在是自愈的）。

为什么不走 53f9b5fc 的「截断解析会话文件」路线：那套要靠「``messages`` 恒为最后
一键」的假设去对抗手改/异常文件——尾随数组键能骗过末键判定、中间损坏的文件会被
列出来、预览窗口的 UTF-8 边界还有洞。sidecar 是机器写的定长小文件，这些机制整个
不需要（对应代码已删除）。

这里的断言全部是确定性的解析计数/内容比对/文件存在性，不用耗时阈值赌 CI 时序；
性能口径（本机实测，复现脚本 ``.scratch/sidecar-bench/bench3.py``；40 会话 × 13
条消息 = 229KB 热态）：``list_meta`` 7.5–8.0ms / ``ChatSession.from_dict`` 0 次；首开
``latest()`` 7.4–8.0ms / 整份解析 1 条；未迁移目录首开 65–67ms（每会话一次全量解析 +
补写 sidecar，一次性）。完整口径见 ``session_store.list_meta`` 的 docstring。
"""
from __future__ import annotations

import json
import threading
import time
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


def _count_message_parses(monkeypatch) -> list[dict]:
    """统计 ChatMessage.from_dict 的调用——它只在消息体被反序列化时发生。"""
    calls: list[dict] = []
    original = chat_models.ChatMessage.from_dict.__func__

    def counting(cls, raw):
        calls.append(raw)
        return original(cls, raw)

    monkeypatch.setattr(chat_models.ChatMessage, "from_dict", classmethod(counting))
    return calls


def _count_session_parses(monkeypatch) -> list[dict]:
    """统计 ChatSession.from_dict 的调用——整份解析会话文件才会走到它。"""
    calls: list[dict] = []
    original = chat_models.ChatSession.from_dict.__func__

    def counting(cls, raw):
        calls.append(raw)
        return original(cls, raw)

    monkeypatch.setattr(chat_models.ChatSession, "from_dict", classmethod(counting))
    return calls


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


def _sidecar(store, session_id: str, character_id: str = CHARACTER) -> Path:
    return ss._meta_path(store._path(character_id, session_id))


def test_save_writes_sidecar_next_to_the_session_file(store):
    """保存时在会话文件旁边原子写 sidecar：字段固定，preview 与 _short_title 同源。"""
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.custom_title = "自定义题"
    session.pinned = True
    session.messages.append(ChatMessage("user", "  第一条   用户消息  "))
    session.messages.append(ChatMessage("assistant", "答复"))
    assert st.save(session) is True
    assert st.flush() is True

    side = _sidecar(st, "s1")
    assert side.is_file()
    payload = json.loads(side.read_text("utf-8"))
    assert payload == {
        "session_id": "s1",
        "character_id": CHARACTER,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "custom_title": "自定义题",
        "pinned": True,
        # preview 是首条 user 消息原文（未压缩空白、未截断）：压缩/截断由
        # _short_title 统一做，列表与全量解析因此逐字一致
        "preview": "  第一条   用户消息  ",
        "message_count": 2,
    }
    meta = st.list_meta(CHARACTER)[0]
    assert meta.preview == payload["preview"]
    assert meta.message_count == len(session.messages)


def test_append_keeps_the_sidecar_in_step(store):
    """追加消息走同一条保存路径：sidecar 的条数/时间/预览跟着变。"""
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    st.save(session)
    assert st.flush() is True
    assert json.loads(_sidecar(st, "s1").read_text("utf-8"))["message_count"] == 0

    fresh, absorbed = st.append_messages(
        session, [ChatMessage("user", "追加进来的开场白"), ChatMessage("assistant", "答复")])
    assert absorbed is False
    assert st.flush() is True

    payload = json.loads(_sidecar(st, "s1").read_text("utf-8"))
    assert payload["message_count"] == 2
    assert payload["preview"] == "追加进来的开场白"
    assert payload["updated_at"] == fresh.updated_at
    assert st.list_meta(CHARACTER)[0].preview == "追加进来的开场白"


@pytest.mark.parametrize("count", [40, 80])
def test_list_meta_does_not_deserialize_message_bodies(store, monkeypatch, count):
    """列表路径一条消息都不解析，也不整份解析会话文件（旧实现 40×13 = 520 次）。"""
    st, _ = store
    _seed(st, count=count, messages=12)
    messages = _count_message_parses(monkeypatch)
    sessions = _count_session_parses(monkeypatch)
    metas = st.list_meta(CHARACTER)
    assert len(metas) == count
    assert messages == []
    assert sessions == []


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
    """40+ 会话：id / 顺序 / 标题（含预览回退）/ 置顶 / 条数 与全量列表逐项一致。"""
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
    assert [meta.message_count for meta in metas] == [len(session.messages) for session in full]
    assert len(metas) == 42
    by_id = {meta.session_id: meta for meta in metas}
    assert by_id["s007"].custom_title == "被置顶的会话"
    assert by_id["s007"].pinned is True
    # 没有自定义标题的：标题来自第一条 user 消息（预览），与全量解析同字同截断
    assert _short_title(by_id["s003"]) == "第3个会话的开场白"


def _write_legacy_session(folder: Path, stem: str, payload: dict) -> Path:
    """写一个「旧版本/手改」的会话文件：没有 sidecar。"""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    return path


def test_list_meta_migrates_legacy_session_without_sidecar(store, monkeypatch):
    """缺 sidecar 的旧会话：整份解析一次 → 补写 sidecar → 之后走快路径。

    顺手覆盖两件截断解析最容易翻车的事：``messages`` 不是最后一键（手改文件），
    以及首条 user 消息排在很后面（旧实现的 64KB 扫描预算会放弃）。
    """
    st, tmp = store
    folder = tmp / "sessions" / CHARACTER
    deep = [{"role": "assistant", "content": "x" * 2000} for _ in range(100)]
    deep.append({"role": "user", "content": "排在很后面的开场白"})
    path = _write_legacy_session(folder, "legacy", {
        "messages": deep,  # 消息数组排在最前：不是 to_dict 的键序
        "updated_at": "2026-10-02T08:00:00+00:00",
        "created_at": "2026-10-02T07:00:00+00:00",
        "session_id": "legacy",
        "character_id": CHARACTER,
        "title": "手改的标题",
        "pinned": True,
    })
    side = ss._meta_path(path)
    assert side.exists() is False

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["legacy"]
    assert metas[0].custom_title == "手改的标题"
    assert metas[0].pinned is True
    assert metas[0].preview == "排在很后面的开场白"
    assert metas[0].message_count == 101
    assert _short_title(metas[0]) == _short_title(st.load("legacy", CHARACTER))

    assert st.flush() is True
    assert side.is_file()
    # 迁移每会话只发生一次：补写之后列表不再整份解析会话文件
    calls = _count_session_parses(monkeypatch)
    assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["legacy"]
    assert calls == []


def test_list_meta_rewrites_corrupt_sidecar(store):
    """sidecar 解析失败/缺必需字段/字段类型不对：回退整份解析并补写。"""
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.messages.append(ChatMessage("user", "真正的开场白"))
    st.save(session)
    assert st.flush() is True
    side = _sidecar(st, "s1")
    good = json.loads(side.read_text("utf-8"))
    broken = {
        "不是 JSON": b"{oops",
        "非法 UTF-8": b"\xff\xfe\x00",
        "缺必需字段": json.dumps(
            {key: value for key, value in good.items() if key != "preview"}).encode("utf-8"),
        "字段类型不对": json.dumps({**good, "message_count": "很多"}).encode("utf-8"),
    }
    for label, raw in broken.items():
        side.write_bytes(raw)
        metas = st.list_meta(CHARACTER)
        assert [meta.session_id for meta in metas] == ["s1"], label
        assert metas[0].preview == "真正的开场白", label
        assert metas[0].message_count == 1, label
        assert st.flush() is True
        assert json.loads(side.read_text("utf-8")) == good, label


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


def test_pending_holds_session_and_sidecar_as_a_pair(store, monkeypatch):
    """未落盘窗口里会话与 sidecar 成对（同一把 io 锁内提交），列表读 pending。

    用「卡住的写盘」把 pending 窗口钉住，不看磁盘也不赌时序：此刻磁盘上的
    sidecar 还是旧标题，列表必须给 pending 的新标题。
    """
    st, _ = store
    _seed(st, count=1, messages=1)
    path = st._path(CHARACTER, "s000")
    side = ss._meta_path(path)
    assert json.loads(side.read_text("utf-8"))["custom_title"] == ""

    writer = ss._writer_for(st.root)
    started = threading.Event()
    release = threading.Event()
    original_write = writer._write

    def blocked(target, payload):
        started.set()
        release.wait(10)
        original_write(target, payload)

    monkeypatch.setattr(writer, "_write", blocked)
    session = st.load("s000", CHARACTER)
    session.custom_title = "还没落盘"
    st.save(session)
    try:
        assert started.wait(10) is True
        assert set(ss._pending_for_dir(st.root, path.parent)) == {path, side}
        assert st.list_meta(CHARACTER)[0].custom_title == "还没落盘"
        assert st.load("s000", CHARACTER).custom_title == "还没落盘"
    finally:
        release.set()
    assert st.flush(timeout=10) is True
    assert json.loads(side.read_text("utf-8"))["custom_title"] == "还没落盘"


def test_list_meta_uses_pending_bytes_when_the_sidecar_is_not_submitted_yet(
    store, monkeypatch,
):
    """成对提交之间的瞬间（pending 里只有会话文件）：列表仍给新内容，不退化。

    如果此刻去读磁盘，拿到的是旧 sidecar（旧标题）——正是这条缝要防的。
    """
    st, _ = store
    _seed(st, count=1, messages=1)
    session = st.load("s000", CHARACTER)
    session.custom_title = "只提交了会话文件"
    payload = json.dumps(session.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
    writer = ss._writer_for(st.root)
    started = threading.Event()
    release = threading.Event()
    original_write = writer._write

    def blocked(target, data):
        started.set()
        release.wait(10)
        original_write(target, data)

    monkeypatch.setattr(writer, "_write", blocked)
    assert writer.submit(st._path(CHARACTER, "s000"), payload) is True  # 只提交会话
    try:
        assert started.wait(10) is True
        assert st.list_meta(CHARACTER)[0].custom_title == "只提交了会话文件"
    finally:
        release.set()
    assert st.flush(timeout=10) is True


def test_list_meta_does_not_touch_disk_for_pending_paths(store, monkeypatch):
    """pending 已覆盖（保存/删除）的路径一个字节都不读磁盘。

    读磁盘既会拿到旧内容（pending 才是最新真相），又会在 Windows 上留下
    「读句柄持有期间后台 unlink/替换」的竞态（WinError 32，批量删会话间歇红）。
    写盘用「卡住的 writer」钉住，不看磁盘也不赌时序。
    """
    st, _ = store
    _seed(st, count=2, messages=1)
    kept = st.load("s001", CHARACTER)
    kept.custom_title = "未落盘的保存"
    writer = ss._writer_for(st.root)
    started = threading.Event()
    release = threading.Event()
    original_write = writer._write

    def blocked(target, payload):
        started.set()
        release.wait(10)
        original_write(target, payload)

    monkeypatch.setattr(writer, "_write", blocked)
    st.save(kept)  # pending 保存，不 flush
    assert started.wait(10) is True
    assert st.delete(st.load("s000", CHARACTER))  # pending 删除，不 flush

    read: list[str] = []
    original = ss._read_meta

    def tracking(path):
        read.append(path.name)
        return original(path)

    monkeypatch.setattr(ss, "_read_meta", tracking)
    try:
        metas = st.list_meta(CHARACTER)
        assert read == []  # 两条路径都在 pending 里
        assert [meta.session_id for meta in metas] == ["s001"]
        assert metas[0].custom_title == "未落盘的保存"
    finally:
        release.set()
    assert st.flush(timeout=10) is True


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


def test_isolating_a_corrupt_session_drops_its_sidecar(store):
    """会话文件读不出来被改名隔离后，指向它的 sidecar 不许留成孤儿。

    也钉住「sidecar 有效、会话文件坏了」的处置口径：手改 json 会让它比 sidecar 新，
    陈旧判据因此把这次写入看成「sidecar 落后了」，列表当场整份解析、解析失败即隔离
    ——旧实现只在 ``load()`` 时才隔离，坏文件会在侧栏留一行幽灵会话直到被打开。
    """
    st, _ = store
    _seed(st, count=2, messages=1)
    path = st._path(CHARACTER, "s000")
    side = ss._meta_path(path)
    assert side.is_file()
    path.write_text("{oops", "utf-8")  # sidecar 还是好的

    # 幽灵行当场消失（不是等 load() 才隔离）
    assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["s001"]
    assert st.load("s000", CHARACTER) is None
    assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["s001"]
    assert list(path.parent.glob("s000.corrupt-*.json"))
    assert side.exists() is False


def test_list_meta_ignores_a_sidecar_without_a_session_file(store):
    """会话文件被外部删了、sidecar 还在：不能凭它列出幽灵会话，且要顺手删掉它。"""
    st, _ = store
    _seed(st, count=2, messages=1)
    path = st._path(CHARACTER, "s000")
    path.unlink()
    assert ss._meta_path(path).is_file()

    assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["s001"]
    assert st.flush() is True  # 删除是 worker 里的动作：等它执行完再看文件
    assert ss._meta_path(path).exists() is False  # 孤儿 sidecar 被顺手删掉，不留垃圾
    assert [meta.session_id for meta in st.list(CHARACTER)] == ["s001"]


def test_delete_removes_session_and_sidecar(store):
    """删除是双删：会话文件与 sidecar 一起消失（漏删就在目录里留孤儿）。"""
    st, _ = store
    _seed(st, count=2, messages=1)
    path = st._path(CHARACTER, "s000")
    side = ss._meta_path(path)
    assert path.is_file() and side.is_file()

    assert st.delete(st.load("s000", CHARACTER)) is True
    assert st.flush() is True
    assert path.exists() is False
    assert side.exists() is False
    assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["s001"]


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
    assert ss._meta_path(path).exists() is False
    assert st.load(session.session_id, CHARACTER) is None


def test_chat_window_first_open_parses_only_the_opened_session(tmp_path, monkeypatch):
    """首开对话窗（modern 与 quick_chat 同路径）只解析被打开的那一条会话。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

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


# ---------------------------- 兜底会话切换（UI） ----------------------------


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


def _bubble_texts(window) -> list[str]:
    return [bubble.content for bubble in window._bubbles]


def test_sidebar_fallback_reloads_bubbles_after_current_session_vanishes(tmp_path):
    """当前会话被外部删掉后：高亮那一行与实际加载的会话、气泡正文三者同源。

    列表按「置顶优先」排序、``latest()`` 只看 updated_at：较旧的置顶会话让两者
    分叉（高亮 pinned-old，实际加载 recent-new）。只修高亮不重载气泡时，界面
    高亮是新会话、气泡还是那条已被删掉的会话的内容。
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
    assert _bubble_texts(window) == ["当前会话正文"]

    # 外部删除（另一个前端/文件被清掉）：本窗口没有任何 pending 记录
    (store.root / CHARACTER / "current-gone.json").unlink()
    store.flush()
    window._refresh_sessions()

    item = window.session_list.item(window.session_list.currentRow())
    assert item is not None
    assert item.data(Qt.ItemDataRole.UserRole) == window.session.session_id
    expected_text = {
        "pinned-old": "置顶的旧会话正文",
        "recent-new": "更新的会话正文",
    }[window.session.session_id]
    assert [message.content for message in window.session.messages] == [expected_text]
    assert _bubble_texts(window) == [expected_text]
    assert window.title_label.text() == _short_title(window.session)
    window.close()
    app.processEvents()


def test_sidebar_fallback_moves_highlight_when_the_first_row_is_unloadable(
    tmp_path, monkeypatch,
):
    """首选兜底会话加载失败：高亮跟着重定位到真正加载成功的那一行，气泡同源。"""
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
    (store.root / CHARACTER / "current-gone.json").unlink()

    original_load = ss.SessionStore.load

    def flaky_load(self, session_id, character_id=None):
        if session_id == "pinned-old":  # 列表与磁盘之间的并发删除：列出但读不出来
            return None
        return original_load(self, session_id, character_id)

    monkeypatch.setattr(ss.SessionStore, "load", flaky_load)
    window._refresh_sessions()

    item = window.session_list.item(window.session_list.currentRow())
    assert item is not None
    assert item.data(Qt.ItemDataRole.UserRole) == window.session.session_id == "recent-new"
    assert _bubble_texts(window) == ["更新的会话正文"]
    assert window.title_label.text() == _short_title(window.session)
    window.close()
    app.processEvents()


def test_legacy_combo_fallback_reloads_bubbles_after_current_session_vanishes(tmp_path):
    """legacy 下拉框同一条缝：兜底切换后高亮、已加载会话与气泡正文同源。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    store = ss.SessionStore(config.dir)
    _seed_three_sessions_for_sidebar(store)

    window = LegacyChatWindow(config, CHARACTER)
    window.select_session("current-gone")
    assert _bubble_texts(window) == ["当前会话正文"]

    (store.root / CHARACTER / "current-gone.json").unlink()
    window._refresh_sessions()

    highlighted = window.session_combo.itemData(window.session_combo.currentIndex())
    expected_text = {
        "pinned-old": "置顶的旧会话正文",
        "recent-new": "更新的会话正文",
    }[window.session.session_id]
    assert highlighted == window.session.session_id
    assert [message.content for message in window.session.messages] == [expected_text]
    assert _bubble_texts(window) == [expected_text]
    # legacy 的 title_label 一直是「角色名 · AI 对话」，会话标题在选中项上
    assert window.session_combo.currentText() == _short_title(window.session)
    window.close()
    app.processEvents()


def test_legacy_combo_fallback_moves_highlight_when_the_first_item_is_unloadable(
    tmp_path, monkeypatch,
):
    """legacy 首选兜底会话加载失败：高亮重定位到真正加载成功的那一项。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    store = ss.SessionStore(config.dir)
    _seed_three_sessions_for_sidebar(store)

    window = LegacyChatWindow(config, CHARACTER)
    window.select_session("current-gone")
    (store.root / CHARACTER / "current-gone.json").unlink()

    original_load = ss.SessionStore.load

    def flaky_load(self, session_id, character_id=None):
        if session_id == "recent-new":  # legacy 下拉框按 updated_at 排：它是首选
            return None
        return original_load(self, session_id, character_id)

    monkeypatch.setattr(ss.SessionStore, "load", flaky_load)
    window._refresh_sessions()

    highlighted = window.session_combo.itemData(window.session_combo.currentIndex())
    assert highlighted == window.session.session_id == "pinned-old"
    assert _bubble_texts(window) == ["置顶的旧会话正文"]
    window.close()
    app.processEvents()


# ------------- 复核 bfa8f799 打回的四项（空列表兜底 / 自愈竞态 / 批量入队 / 字段校验） -------------


def _pump_until(app, predicate, timeout: float = 8.0) -> bool:
    """事件循环推进直到条件成立（事件同步 + 宽预算，不赌固定 sleep）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
    app.processEvents()
    return predicate()


class _BlockingProvider:
    """流式 provider：进到 stream 就举牌，卡到 ``release`` 置位才吐一个字。

    取消语义要看得见「cancel 事件被置位」，也要能控制「回复何时到达」，所以
    必须卡在 provider 里跑真实 worker，而不是 mock 掉 worker。
    """

    def __init__(self, reply: str):
        self.reply = reply
        self.cancels: list[threading.Event] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def stream(self, messages, config, cancel):
        self.cancels.append(cancel)
        self.entered.set()
        assert self.release.wait(10)
        yield self.reply


class _InstantProvider:
    """立即吐一条回复的 provider（验证兜底后的新会话能正常收回复）。"""

    def __init__(self, reply: str):
        self.reply = reply

    def stream(self, messages, config, cancel):
        yield self.reply


def _open_chat_window(config, kind: str):
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.chat.widgets import ChatWindow

    return (ChatWindow if kind == "modern" else LegacyChatWindow)(config, CHARACTER)


@pytest.mark.parametrize("kind", ["modern", "legacy"])
def test_empty_list_fallback_cancels_reloads_and_resets(tmp_path, kind):
    """最后一条会话被外部删掉（列表为空）也是一次身份变更：取消 + 重载 + 重置。

    空列表兜底曾经绕过完整流程（新建分支直接赋 ``self.session``，``reloaded``
    留 None）：气泡留着已删会话的正文、在飞请求不取消、旧回复最终写进新会话 id。
    """
    from PySide6.QtWidgets import QApplication

    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    store = ss.SessionStore(config.dir)
    current = store.create(CHARACTER, "p1", "sys")
    current.session_id = "only-session"
    current.messages.append(ChatMessage("user", "已删会话的正文"))
    assert store.save(current) and store.flush() is True

    window = _open_chat_window(config, kind)
    window.select_session("only-session")
    assert _bubble_texts(window) == ["已删会话的正文"]

    provider = _BlockingProvider("旧请求的回复")
    window.service.provider = provider
    window.service.memory_extract_hook = None
    window.composer.input.setPlainText("发给已删会话的问题")
    window.send_message()
    assert provider.entered.wait(10) is True

    try:
        # 外部删除：本窗口没有任何 pending 记录，列表变空
        assert store.delete(current) and store.flush() is True
        window._refresh_sessions()
        new_id = window.session.session_id
        assert new_id != "only-session"
        assert provider.cancels[0].is_set() is True  # 在飞请求被取消
        assert _bubble_texts(window) == []  # 气泡正文跟着换掉
        assert window.session.messages == []
    finally:
        provider.release.set()

    assert _pump_until(app, lambda: not window.service.has_running_workers()) is True
    app.processEvents()
    # 被取消那一轮的回复不得写进新会话
    assert [message.content for message in window.session.messages] == []
    assert store.flush() is True
    reloaded = store.load(new_id, CHARACTER)
    assert reloaded is not None
    assert [message.content for message in reloaded.messages] == []

    # 兜底后的新会话照常工作：下一轮回复落进它
    window.service.provider = _InstantProvider("兜底后的回复")
    window.composer.input.setPlainText("兜底后的问题")
    window.send_message()
    assert _pump_until(
        app,
        lambda: any(message.role == "assistant" for message in window.session.messages),
    ) is True
    assert store.flush() is True
    saved = store.load(window.session.session_id, CHARACTER)
    assert saved is not None
    assert [(message.role, message.content) for message in saved.messages] == [
        ("user", "兜底后的问题"), ("assistant", "兜底后的回复"),
    ]
    window.close()
    app.processEvents()


def test_heal_does_not_overwrite_a_concurrent_save(store, monkeypatch):
    """自愈补写前复核文件签名：读 meta 之后有新保存落盘，旧 meta 不许写回。

    pending 检查盖不住这种交错——保存已经 flush 完成、pending 为空，只有
    「读时那份内容还在不在」能拦住旧标题覆盖新 sidecar。
    """
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.custom_title = "旧标题"
    session.messages.append(ChatMessage("user", "旧正文"))
    assert st.save(session) and st.flush() is True
    path = st._path(CHARACTER, "s1")
    side = ss._meta_path(path)
    side.unlink()  # 旧会话：没有 sidecar，触发自愈迁移

    original = ss._read_meta

    def interleave(target, **kwargs):
        result = original(target, **kwargs)
        session.custom_title = "新标题"
        assert st.save(session) and st.flush() is True
        return result

    monkeypatch.setattr(ss, "_read_meta", interleave)
    st.list_meta(CHARACTER)
    assert st.flush() is True

    assert json.loads(side.read_text("utf-8"))["custom_title"] == "新标题"
    assert st.list_meta(CHARACTER)[0].custom_title == "新标题"


def test_heal_does_not_resurrect_a_deleted_session(store, monkeypatch):
    """补写前复核签名：会话文件已经消失就不补 sidecar（不留孤儿文件）。"""
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.messages.append(ChatMessage("user", "旧正文"))
    assert st.save(session) and st.flush() is True
    path = st._path(CHARACTER, "s1")
    side = ss._meta_path(path)
    side.unlink()

    original = ss._read_meta

    def interleave(target, **kwargs):
        result = original(target, **kwargs)
        assert st.delete(session) and st.flush() is True
        return result

    monkeypatch.setattr(ss, "_read_meta", interleave)
    st.list_meta(CHARACTER)
    assert st.flush() is True

    assert path.exists() is False
    assert side.exists() is False  # 孤儿 sidecar 没有复活
    assert st.list_meta(CHARACTER) == []


def test_save_submits_session_and_sidecar_as_one_work_item(store, monkeypatch):
    """会话 + sidecar 是**一个** work item：worker 写会话文件的瞬间读侧也不撕裂。

    分两次提交时，会话文件刚换、sidecar 还没换的那一刹那，另一个窗口的列表刷新
    会看到「正文是新的、标题还是旧的」。这里把 worker 卡在 sidecar 的写盘上，那个
    瞬间就是**确定**可复现的：磁盘上的会话已是新内容，列表必须给新标题。
    """
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.messages.append(ChatMessage("user", "旧正文"))
    assert st.save(session) and st.flush() is True
    path = st._path(CHARACTER, "s1")
    side = ss._meta_path(path)

    writer = ss._writer_for(st.root)
    started = threading.Event()
    release = threading.Event()
    original_write = writer._write

    def blocked(target, payload):
        if ss._is_sidecar(target):
            started.set()
            assert release.wait(10)
        original_write(target, payload)

    monkeypatch.setattr(writer, "_write", blocked)
    session.custom_title = "新标题"
    session.messages.append(ChatMessage("user", "新正文"))
    assert st.save(session) is True
    try:
        assert started.wait(10) is True
        # 同一个 item 里同时覆盖两条路径
        batches = writer.pending_batches()
        assert len(batches) == 1
        assert set(batches[0]) == {path, side}
        # 会话文件已经在磁盘上换成新内容，列表标题仍必须是新的（不读旧 sidecar）
        on_disk = json.loads(path.read_text("utf-8"))
        assert [item["content"] for item in on_disk["messages"]] == ["旧正文", "新正文"]
        assert st.list_meta(CHARACTER)[0].custom_title == "新标题"
        assert [m.content for m in st.load("s1", CHARACTER).messages] == ["旧正文", "新正文"]
    finally:
        release.set()
    assert st.flush() is True
    assert json.loads(side.read_text("utf-8"))["custom_title"] == "新标题"


def test_delete_submits_session_and_sidecar_as_one_work_item(store, monkeypatch):
    """删除同样是一个 work item：pending 层同时盖住两条路径，没有半截删除态。"""
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.messages.append(ChatMessage("user", "正文"))
    assert st.save(session) and st.flush() is True
    path = st._path(CHARACTER, "s1")
    side = ss._meta_path(path)

    writer = ss._writer_for(st.root)
    started = threading.Event()
    release = threading.Event()
    original_unlink = ss._unlink_with_retry

    def blocked(target):
        started.set()
        release.wait(10)
        original_unlink(target)

    monkeypatch.setattr(ss, "_unlink_with_retry", blocked)
    assert st.delete(session) is True
    try:
        assert started.wait(10) is True
        batches = writer.pending_batches()
        assert any(set(batch) == {path, side} for batch in batches)
        assert st.list_meta(CHARACTER) == []  # 半截删除态不存在：列表里已经没有了
        assert st.load("s1", CHARACTER) is None
    finally:
        release.set()
    assert st.flush() is True
    assert path.exists() is False and side.exists() is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("message_count", float("inf")),  # 1e309 → inf：int() 抛 OverflowError
        ("message_count", -1),
        ("message_count", "3"),
        ("message_count", True),
        ("pinned", "false"),  # bool("false") 是 True：置顶状态会反掉
        ("pinned", 0),
        ("custom_title", {"bad": 1}),  # str() 会把坏数据洗成 "{'bad': 1}"
        ("custom_title", None),
        ("preview", 5),
        ("character_id", 7),
        ("created_at", ["2026-10-01"]),
        ("updated_at", False),
    ],
)
def test_sidecar_field_types_fall_back_to_the_session_file(store, field, value):
    """sidecar 字段类型不对 → 当损坏处理（整份解析 + 补写），既不抛异常也不采信。

    强转是有害的：``pinned="false"`` 会变 True、``custom_title={"bad":1}`` 会被
    转成字符串显示在标题行上、``int(inf)`` 直接抛 OverflowError 把整个会话列表
    打崩。这里逐字段验证：列表照常出来（内容取自会话文件），sidecar 被补写成
    写侧的正确形状。
    """
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.custom_title = "真标题"
    session.pinned = True
    session.messages.append(ChatMessage("user", "正文"))
    assert st.save(session) and st.flush() is True
    side = ss._meta_path(st._path(CHARACTER, "s1"))
    good = json.loads(side.read_text("utf-8"))
    side.write_text(json.dumps({**good, field: value}), "utf-8")

    metas = st.list_meta(CHARACTER)  # 不得抛 OverflowError/TypeError
    assert [meta.session_id for meta in metas] == ["s1"]
    meta = metas[0]
    assert meta.custom_title == "真标题"
    assert meta.pinned is True
    assert meta.preview == "正文"
    assert meta.message_count == 1

    assert st.flush() is True  # 自愈补写已落盘
    assert json.loads(side.read_text("utf-8")) == good  # 内容与类型都恢复成写侧形状
    assert st.load("s1", CHARACTER) is not None


def test_batch_absorption_keeps_flush_honest(store, monkeypatch):
    """后提交的 item 吸收掉先提交的孤儿 ops：被吸收的 item 不能把 flush 卡死。

    自愈补写只提交 sidecar（独立 item），紧接着的一次 save 会把这个 sidecar 路径
    收进「会话 + sidecar」那一批——旧 item 被摘空出队。它已经被计进 flush 的目标
    计数，不补一次「已处理」就会让 flush 永远等一个不会到来的落盘回合（表现为
    保存后 flush 超时返回 False，用户看到「写盘失败」）。
    """
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.messages.append(ChatMessage("user", "正文"))
    assert st.save(session) and st.flush() is True
    side = ss._meta_path(st._path(CHARACTER, "s1"))
    side.unlink()  # 触发自愈：只提交 sidecar 的独立 item

    writer = ss._writer_for(st.root)
    started = threading.Event()
    release = threading.Event()
    original_write = writer._write

    def blocked(target, payload):
        started.set()
        release.wait(10)
        original_write(target, payload)

    monkeypatch.setattr(writer, "_write", blocked)
    st.list_meta(CHARACTER)  # 自愈补写排进队列
    assert started.wait(10) is True
    assert [sorted(p.name for p in batch) for batch in writer.pending_batches()] == [
        ["s1.meta"],
    ]
    session.custom_title = "新标题"
    assert st.save(session) is True  # 吸收掉孤儿 sidecar op
    assert [sorted(p.name for p in batch) for batch in writer.pending_batches()] == [
        ["s1.json", "s1.meta"],
    ]
    release.set()
    assert st.flush(timeout=10) is True  # 被吸收的 item 不拖住 flush
    assert json.loads(side.read_text("utf-8"))["custom_title"] == "新标题"

# ---------------- 陈旧性批次（sidecar 自愈 / 命名空间 / 孤儿清理） ----------------


def test_list_meta_heals_a_sidecar_left_stale_by_a_failed_write(store, monkeypatch):
    """sidecar 写失败一次后，侧栏不许永久陈旧（probe5 回归）。

    写盘侧只有 sidecar 失败（杀软/索引服务占用，WinError 32）：会话 json 已经是新
    标题/新正文，sidecar 还是旧的。旧实现只要 sidecar 能解析就直接采信，于是
    ``save()`` 返回 True、``load()`` 是新标题、``list_meta()`` 永远旧标题——刷新多少
    次都不自愈，``flush()`` 也拉不回来（那次失败已经上报过了）。

    修法：快路径要求 sidecar 的 mtime >= 会话文件的 mtime，不成立就整份解析并补写。
    写盘实现用构造期注入（``_WriterRegistry`` 工厂参数），不做「先 save 再替换全局」
    的时序假设；只失败一次，随后的自愈补写必须能真的落盘。
    """
    st, _ = store
    real_write = ss._atomic_write
    armed = {"on": False}

    def flaky(path, payload):
        if armed["on"] and ss._is_sidecar(path):
            armed["on"] = False  # 只失败这一次：自愈补写要能落盘
            raise PermissionError("模拟 WinError 32：sidecar 被占用")
        return real_write(path, payload)

    monkeypatch.setattr(
        ss, "_registry",
        ss._WriterRegistry(lambda root: ss._AsyncWriter(root, write=flaky)),
    )

    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.custom_title = "旧标题"
    session.messages.append(ChatMessage("user", "旧正文"))
    assert st.save(session) is True
    assert st.flush() is True
    side = ss._meta_path(st._path(CHARACTER, "s1"))
    assert json.loads(side.read_text("utf-8"))["custom_title"] == "旧标题"

    session = st.load("s1", CHARACTER)
    session.custom_title = "用户刚改的标题"
    session.messages.append(ChatMessage("user", "第二句话"))
    armed["on"] = True
    assert st.save(session) is True  # 会话文件提交成功
    assert st.flush() is False  # sidecar 落盘失败：flush 诚实上报
    # 磁盘上的 sidecar 确实陈旧（这不是测试造出来的假象，正是缺陷现场）
    assert json.loads(side.read_text("utf-8"))["custom_title"] == "旧标题"
    assert json.loads(st._path(CHARACTER, "s1").read_text("utf-8"))["title"] == "用户刚改的标题"

    metas = st.list_meta(CHARACTER)  # 陈旧判据：整份解析 + 补写
    assert [meta.session_id for meta in metas] == ["s1"]
    assert metas[0].custom_title == "用户刚改的标题"
    assert metas[0].preview == "旧正文"
    assert metas[0].message_count == 2
    assert st.load("s1", CHARACTER).custom_title == "用户刚改的标题"

    assert st.flush() is True  # 自愈补写落盘
    assert json.loads(side.read_text("utf-8"))["custom_title"] == "用户刚改的标题"
    # 补写之后回到快路径：不再整份解析
    calls = _count_session_parses(monkeypatch)
    assert [meta.custom_title for meta in st.list_meta(CHARACTER)] == ["用户刚改的标题"]
    assert calls == []
    # 关掉本用例注入的 writer（monkeypatch 之后模块里已经没有它的引用）
    assert ss._registry.close_all() is True


def test_list_meta_self_heals_after_the_session_file_is_hand_edited(store, monkeypatch):
    """手改会话 json（标题/置顶）：列表按文件内容显示，并把 sidecar 补成一致。

    旧口径要求「手改 json 必须连 sidecar 一起删/改」，否则 sidecar 是权威源、侧栏
    永久旧标题。现在 mtime 判据发现 json 更新，整份解析一次并补写——用户不需要知道
    sidecar 的存在。补写之后回到快路径（0 次整份解析）。
    """
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "s1"
    session.custom_title = "程序写的标题"
    session.messages.append(ChatMessage("user", "开场白"))
    assert st.save(session) and st.flush() is True
    path = st._path(CHARACTER, "s1")
    side = ss._meta_path(path)

    payload = json.loads(path.read_text("utf-8"))
    payload["title"] = "手改的标题"
    payload["pinned"] = True
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")  # 只改会话文件
    # 前提写死在断言里：手改之后会话文件必须更新（不靠「等一下」赌时钟精度）
    assert path.stat().st_mtime_ns > side.stat().st_mtime_ns

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["s1"]
    assert metas[0].custom_title == "手改的标题"
    assert metas[0].pinned is True
    assert st.flush() is True
    assert json.loads(side.read_text("utf-8"))["custom_title"] == "手改的标题"

    calls = _count_session_parses(monkeypatch)
    assert st.list_meta(CHARACTER)[0].custom_title == "手改的标题"
    assert calls == []


def test_list_meta_migrates_the_legacy_sidecar_name(store, monkeypatch):
    """上一版 ``<id>.meta.json``：就地改名成 ``<id>.meta``，不重新解析会话文件。

    4.4.0 回退视角（只认 ``*.json`` 是会话）会把它当空会话列出幻影行，在那一行里
    发消息还会覆盖真实会话文件（probe4 实测）。改名保留 mtime，陈旧判据照旧成立：
    内容本来就是与 json 同批写的，改名不该触发一次整份解析。

    改名现在**由写盘 worker 执行**（执行点再复核内容，见 ``submit_guarded``），
    所以文件状态断言前要 ``flush()``；而列表本身仍然一次整份解析都不做——旧名那份
    已经验明是 sidecar，``list_meta`` 直接把它当 sidecar 读（``_read_meta`` 的
    ``sidecar_path``）。
    """
    st, _ = store
    _seed(st, count=2, messages=2)
    folder = st.root / CHARACTER
    renamed: dict[str, Path] = {}
    before: dict[str, dict] = {}
    for session_id in ("s000", "s001"):
        current = ss._meta_path(folder / f"{session_id}.json")
        before[session_id] = json.loads(current.read_text("utf-8"))
        legacy = current.with_name(current.name[:-len(ss._META_SUFFIX)] + ss._LEGACY_META_SUFFIX)
        current.rename(legacy)
        renamed[session_id] = legacy

    calls = _count_session_parses(monkeypatch)
    metas = {meta.session_id: meta for meta in st.list_meta(CHARACTER)}
    assert calls == []  # 只改名，不整份解析（否则每会话多一次全量反序列化）
    assert set(metas) == {"s000", "s001"}
    assert metas["s000"].preview == before["s000"]["preview"]
    assert st.flush() is True  # 改名是 worker 里的动作：等它执行完再看文件
    for session_id, legacy in renamed.items():
        assert legacy.exists() is False  # 旧名字不留下来
        migrated = ss._meta_path(folder / f"{session_id}.json")
        assert migrated.is_file()
        assert json.loads(migrated.read_text("utf-8")) == before[session_id]


def test_sidecars_stay_out_of_the_json_namespace(store):
    """目录里的 ``*.json`` 只有会话本身：4.4.0 视角不再有幻影行（probe4 回归）。

    ``.meta.json`` 时代，只认 ``*.json`` 的旧 ``list()`` 会把 sidecar 当会话整份
    加载：解析出来是空会话（``messages=[]``），在幻影行里发消息还会保存回
    ``<id>.meta.json``。sidecar 改用 ``.meta`` 后，旧代码根本看不到它。
    """
    st, _ = store
    _seed(st, count=3, messages=2)
    folder = st.root / CHARACTER

    assert sorted(path.name for path in folder.glob("*.json")) == [
        "s000.json", "s001.json", "s002.json",
    ]
    assert not list(folder.glob("*.meta.json"))
    for path in folder.glob("*.json"):
        session = st.load(path.stem, CHARACTER)
        assert session is not None and len(session.messages) == 3  # 没有空会话
    assert {path.stem for path in folder.glob("*.meta")} == {"s000", "s001", "s002"}


def test_a_session_id_ending_in_meta_is_not_mistaken_for_a_legacy_sidecar(store):
    """id 以 ``.meta`` 结尾的会话（存储键 ``x.meta.json``）与旧 sidecar 同形。

    分类规则只看内容：``_META_FIELDS`` 齐备且没有 ``messages`` 才是旧 sidecar，
    否则一律当真实会话。破坏性迁移（改名/删除）不能只凭「兄弟文件 ``x.json``
    存在」推定内容类型——真实会话不能被当派生物改名或删掉（那是丢数据），
    旧 sidecar 也必须照旧迁走。
    """
    st, _ = store
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "notes.meta"
    session.messages.append(ChatMessage("user", "带点号的 id"))
    assert st.save(session) and st.flush() is True
    folder = st.root / CHARACTER
    assert (folder / "notes.meta.json").is_file()

    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["notes.meta"]
    assert metas[0].preview == "带点号的 id"
    assert st.load("notes.meta", CHARACTER) is not None
    assert (folder / "notes.meta.json").is_file()  # 真实会话文件没被改名/删除
    assert ss._meta_path(folder / "notes.meta.json").is_file()  # sidecar 叫 notes.meta.meta


def test_two_real_sessions_where_one_id_ends_in_meta_both_survive(store):
    """``x`` 与 ``x.meta`` 两个真实会话共存：旧 sidecar 迁移不许吃掉后者。

    现场：``x.json``（会话 x）、``x.meta``（x 的 sidecar）、``x.meta.json``（会话
    ``x.meta`` 的存储文件）、``x.meta.meta``（x.meta 的 sidecar）。``x.meta.json``
    与旧名字的 sidecar 同形，旧分类器先看「有没有兄弟 ``x.json``」，有就当旧
    sidecar 迁移——而迁移目标 ``x.meta`` 已经存在，于是走「丢掉旧文件」分支，
    把会话 ``x.meta`` 的正文（**唯一真身**）删掉。

    修法：内容验证优先于兄弟文件推定（``_looks_like_sidecar``），内容像真实会话
    就留在旧名字上不迁移。这里断言两者都在、内容正确、目录里一个文件都没少。
    """
    st, _ = store
    for session_id, text in (("x", "正文-x"), ("x.meta", "正文-x.meta")):
        session = st.create(CHARACTER, "p1", "sys")
        session.session_id = session_id
        session.messages.append(ChatMessage("user", text))
        assert st.save(session) and st.flush() is True
    folder = st.root / CHARACTER
    before = sorted(path.name for path in folder.iterdir())
    assert before == ["x.json", "x.meta", "x.meta.json", "x.meta.meta"]

    for _ in range(2):  # 迁移/孤儿清理都不得改动任何文件（幂等）
        metas = {meta.session_id: meta for meta in st.list_meta(CHARACTER)}
        assert set(metas) == {"x", "x.meta"}
        assert metas["x"].preview == "正文-x"
        assert metas["x.meta"].preview == "正文-x.meta"
        assert sorted(path.name for path in folder.iterdir()) == before

    assert ss._looks_like_sidecar(folder / "x.meta") is True
    assert ss._looks_like_sidecar(folder / "x.meta.json") is False
    assert st.load("x", CHARACTER).messages[0].content == "正文-x"
    assert st.load("x.meta", CHARACTER).messages[0].content == "正文-x.meta"
    assert st.flush() is True  # 没有残留的自愈补写


def test_pending_paths_keep_a_dot_meta_session_id_apart(tmp_path, monkeypatch):
    """未落盘阶段（pending）的 id 归一：``x.meta.json`` 属于会话 ``x.meta``。

    当前命名只有「``<id>.json`` = 会话、``<id>.meta`` = sidecar」，旧的
    ``.meta.json`` 后缀规则只该用在迁移层（磁盘上已存在、且内容验证过的旧文件）。
    pending 路径若还按旧规则剥后缀，刚提交的 ``x.meta`` 会被记在 ``x`` 名下：
    ``load('x.meta')`` 读不到自己的 pending、``load('x')`` 反而读到 ``x.meta``
    的正文，列表里也只剩一个错位的 id。
    """
    entered, release = threading.Event(), threading.Event()

    def blocked(path, payload):
        entered.set()
        assert release.wait(timeout=10.0), "测试释放信号未到达"
        ss._atomic_write(path, payload)

    monkeypatch.setattr(
        ss, "_registry",
        ss._WriterRegistry(lambda root: ss._AsyncWriter(root, write=blocked)),
    )
    st = ss.SessionStore(tmp_path)
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "notes.meta"
    session.messages.append(ChatMessage("user", "未落盘的正文"))
    try:
        assert st.save(session) is True
        assert entered.wait(timeout=5.0), "写盘未在时限内开始"
        # pending 阶段：id 归一必须分得清 notes 与 notes.meta
        pending = st.load("notes.meta", CHARACTER)
        assert pending is not None and pending.messages[0].content == "未落盘的正文"
        assert st.load("notes", CHARACTER) is None
        assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["notes.meta"]
    finally:
        release.set()
    w = ss._registry.get_writer(st.root)
    assert w is not None and w.close(timeout=15.0) is True
    # 落盘之后仍然只有这一条，且正文/元信息都取自它自己的文件
    assert st.load("notes.meta", CHARACTER).messages[0].content == "未落盘的正文"
    assert st.load("notes", CHARACTER) is None
    metas = st.list_meta(CHARACTER)
    assert [meta.session_id for meta in metas] == ["notes.meta"]
    assert metas[0].preview == "未落盘的正文"

# ---------------- 破坏性清理的 TOCTOU（第四轮复核：条件删除走 writer） ----------------


def test_legacy_migration_keeps_a_session_saved_after_the_content_recheck(store, monkeypatch):
    """提交侧复核与真正的 unlink 之间落盘的正文，不许被迁移删掉（第四轮复核缺陷）。

    现场：``x.json`` + ``x.meta``（会话 ``x`` 与它的 sidecar）、``x.meta.json`` 里躺着
    旧 sidecar 的内容。``x.meta.json`` 同时也是「id 为 ``x.meta`` 的会话」的存储键，
    两者同形只能按内容分——分类那一刻它像 sidecar，迁移准备丢掉它（目标 ``x.meta``
    已经存在）。就在这个判断之后、真正 unlink 之前，另一个窗口保存了会话 ``x.meta``，
    正文写进的正是这条路径：旧实现在这里把刚保存的正文删了（复核探针实测
    ``real_session_exists`` True→False）。

    修法：删除提交给写盘 worker（``submit_guarded``），复核在 worker 执行点跑——那里
    与所有写盘串行，看到的内容已经是真实会话，于是跳过，正文留在盘上。
    """
    st, _ = store
    folder = st.root / CHARACTER
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "x"
    session.messages.append(ChatMessage("user", "x 的正文"))
    assert st.save(session) and st.flush() is True
    victim = folder / "x.meta.json"
    victim.write_bytes(ss._meta_path(folder / "x.json").read_bytes())  # 旧名 sidecar
    assert ss._looks_like_sidecar(victim) is True
    assert ss._meta_path(folder / "x.json").is_file()  # 迁移会走「目标已存在」分支

    real_session = st.create(CHARACTER, "p1", "sys")
    real_session.session_id = "x.meta"
    real_session.messages.append(ChatMessage("user", "复核之后才保存的正文"))
    saved: list[str] = []
    real_check = ss._legacy_entry_is_sidecar

    def check_then_save(entry):
        result = real_check(entry)
        if Path(entry.path) == victim and result and not saved:
            # 交错点：内容复核已经通过、删除还没执行，此刻真实会话落到同一路径
            assert st.save(real_session) and st.flush() is True
            saved.append("done")
        return result

    monkeypatch.setattr(ss, "_legacy_entry_is_sidecar", check_then_save)
    st.list_meta(CHARACTER)
    assert saved == ["done"], "交错没有建立：保存必须发生在内容复核之后"
    assert st.flush() is True  # 条件删除由 worker 执行：等它跑完再看文件

    assert victim.is_file(), "刚保存的真实会话正文被迁移删掉了"
    assert json.loads(victim.read_text("utf-8"))["messages"][0]["content"] == "复核之后才保存的正文"
    assert st.load("x.meta", CHARACTER).messages[0].content == "复核之后才保存的正文"
    assert set(meta.session_id for meta in st.list_meta(CHARACTER)) == {"x", "x.meta"}


def test_orphan_cleanup_keeps_a_session_saved_after_the_content_recheck(store, monkeypatch):
    """孤儿清理同理：会话文件缺席的判断之后落盘的正文，不许被删掉。

    现场只有 ``p1/x.meta.json``（旧 sidecar 的内容，会话 ``x`` 早就没了），扫描把它归
    成孤儿；就在这条判断之后、unlink 之前，另一个窗口保存了会话 ``x.meta``。旧实现
    直接删掉这条路径，正文随之消失（复核探针 ``ORPHAN_AFTER_CONTENT_RECHECK_REAL_
    SESSION_DELETED``）。

    修法：删除由 worker 执行，执行点复核「会话文件仍不在 + 内容仍是 sidecar」，任一
    不成立就跳过。``_drop_orphan_sidecars`` 走的是同一个 guard。
    """
    st, _ = store
    folder = st.root / CHARACTER
    folder.mkdir(parents=True)
    victim = folder / "x.meta.json"
    victim.write_bytes(ss._meta_to_bytes(ss.SessionMeta(
        session_id="x", character_id=CHARACTER, created_at="t0", updated_at="t0",
        preview="上一版留下的 sidecar",
    )))
    assert ss._looks_like_sidecar(victim) is True
    assert not (folder / "x.json").exists()  # 会话 x 不在：这条是孤儿

    real_session = st.create(CHARACTER, "p1", "sys")
    real_session.session_id = "x.meta"
    real_session.messages.append(ChatMessage("user", "复核之后才保存的正文"))
    saved: list[str] = []
    real_check = ss._legacy_entry_is_sidecar

    def check_then_save(entry):
        result = real_check(entry)
        if Path(entry.path) == victim and result and not saved:
            assert st.save(real_session) and st.flush() is True
            saved.append("done")
        return result

    monkeypatch.setattr(ss, "_legacy_entry_is_sidecar", check_then_save)
    st.list_meta(CHARACTER)
    assert saved == ["done"], "交错没有建立：保存必须发生在内容复核之后"
    assert st.flush() is True  # 条件删除由 worker 执行：等它跑完再看文件

    assert victim.is_file(), "刚保存的真实会话正文被孤儿清理删掉了"
    assert st.load("x.meta", CHARACTER).messages[0].content == "复核之后才保存的正文"
    assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["x.meta"]


# ---------------- 读侧不被「还没执行的维护」骗（第五轮复核） ----------------


@pytest.mark.parametrize(
    "rename_lands_first", [True, False], ids=["rename-landed", "rename-queued"],
)
def test_list_meta_does_not_full_parse_around_the_legacy_rename(
    store, monkeypatch, rename_lands_first,
):
    """旧名改名的两种交错都不许退回整份解析（复核 ``NEW_MOVE_READ_FULL_PARSE``）。

    扫描记下旧名 ``<id>.meta.json``，改名交给写盘 worker 执行——「扫描时的名字」与
    「``_read_meta`` 读时的名字」之间因此隔着一个任意的短窗口：

    - ``rename-landed``：worker 在读之前就把改名做完了，旧名此刻读不到；
    - ``rename-queued``：worker 被闸门挡住，改名还排在队列里，旧名文件仍在磁盘上。

    旧实现在前一种时序上把「旧名读不到」当成「没有 sidecar」，退回整份解析：一个
    已经生效的改名换来每会话一次全量反序列化（首开列表从此多付一遍 40 会话的账）。
    两种时序都必须零次解析，且读出来的内容与改名无关。
    """
    st, _ = store
    _seed(st, count=2, messages=2)
    folder = st.root / CHARACTER
    for session_id in ("s000", "s001"):
        current = ss._meta_path(folder / f"{session_id}.json")
        current.rename(current.with_name(
            current.name[:-len(ss._META_SUFFIX)] + ss._LEGACY_META_SUFFIX
        ))

    writer = ss._writer_for(st.root)
    started, release = threading.Event(), threading.Event()
    gate = st.root / "gate"
    real_write = writer._write

    def gated(target, payload):
        if target == gate:
            started.set()
            assert release.wait(timeout=10.0), "测试释放信号未到达"
        real_write(target, payload)

    migrate = st._migrate_legacy_sidecars

    def landed(entries_folder, entries):
        migrate(entries_folder, entries)
        assert st.flush(timeout=10.0) is True  # worker 执行完改名：旧名已经读不到
        for session_id in ("s000", "s001"):
            assert ss._meta_path(folder / f"{session_id}.json").is_file()
            assert not (folder / f"{session_id}.meta.json").exists()

    def queued(entries_folder, entries):
        migrate(entries_folder, entries)
        assert started.wait(timeout=5.0) is True, "闸门写盘未在时限内开始"
        for session_id in ("s000", "s001"):  # 闸门挡住 worker：旧名文件仍在磁盘上
            assert (folder / f"{session_id}.meta.json").is_file()

    try:
        if not rename_lands_first:
            monkeypatch.setattr(writer, "_write", gated)
            assert writer.submit(gate, b"gate") is True
            assert started.wait(timeout=10.0) is True, "闸门写盘未在时限内开始"
        monkeypatch.setattr(
            st, "_migrate_legacy_sidecars", landed if rename_lands_first else queued,
        )
        calls = _count_session_parses(monkeypatch)
        metas = {meta.session_id: meta for meta in st.list_meta(CHARACTER)}
        assert calls == [], "一次已经生效的改名换来了一次整份解析"
        assert set(metas) == {"s000", "s001"}
        assert [metas["s000"].preview, metas["s001"].preview] == [
            "第0个会话的开场白", "第1个会话的开场白",
        ]
    finally:
        release.set()
    assert st.flush(timeout=10.0) is True
    for session_id in ("s000", "s001"):  # 改名最终都落地：旧名一个不剩
        assert not (folder / f"{session_id}.meta.json").exists()
        assert ss._meta_path(folder / f"{session_id}.json").is_file()


def test_a_queued_cleanup_does_not_hide_a_session_already_on_disk(store, monkeypatch):
    """条件清理已登记、guard 还没执行时，load/list/append 一律照读磁盘正文。

    现场（复核 ``NEW_GUARDED_PENDING_MASKS_REAL``）：``notes.meta.json`` 既是「id 为
    ``notes.meta`` 的会话」的正文，也和旧 sidecar 同形。扫描按内容把它归成旧 sidecar，
    于是登记了一条条件清理（改名/丢弃）——guard 要等 worker 执行点才跑，此刻磁盘上的
    正文完全有效。旧读侧只投影 payload：``None`` 被当成「已删除」，于是 ``load()``
    返回 None、列表少一行、``append_messages`` 直接返回 ``(None, False)``：正文还在，
    用户却发不出消息。

    修法：pending 快照带出「是不是条件维护」（``_PendingOp.guarded``）。显式删除仍是
    墓碑（``test_pending_delete_hides_from_load_and_list``），条件维护则对读侧无意见。
    """
    st, _ = store
    folder = st.root / CHARACTER
    session = st.create(CHARACTER, "p1", "sys")
    session.session_id = "notes.meta"
    session.messages.append(ChatMessage("user", "磁盘上的正文"))
    assert st.save(session) and st.flush() is True
    victim = folder / "notes.meta.json"

    writer = ss._writer_for(st.root)
    started, release = threading.Event(), threading.Event()
    gate = st.root / "gate"
    real_write = writer._write

    def gated(target, payload):
        if target == gate:
            started.set()
            assert release.wait(timeout=10.0), "测试释放信号未到达"
        real_write(target, payload)

    monkeypatch.setattr(writer, "_write", gated)
    try:
        # 闸门把 worker 钉在「登记了清理、一个字节都还没动」的状态
        assert writer.submit(gate, b"gate") is True
        assert started.wait(timeout=10.0) is True, "闸门写盘未在时限内开始"
        assert writer.submit_guarded([(victim, lambda: False, None)]) is True

        loaded = st.load("notes.meta", CHARACTER)
        assert loaded is not None and loaded.messages[0].content == "磁盘上的正文"
        assert [meta.session_id for meta in st.list_meta(CHARACTER)] == ["notes.meta"]
        # 读侧分流的依据：这条待写操作是条件维护（还没动手），不是删除墓碑
        pending = ss._pending_for_dir(st.root, folder)
        assert pending[victim].guarded is True and pending[victim].payload is None
        assert victim.is_file()  # 清理还没执行：正文仍在磁盘上
        fresh, _absorbed = st.append_messages(loaded, [ChatMessage("user", "追加的一行")])
        assert fresh is not None and fresh.messages[-1].content == "追加的一行"
    finally:
        release.set()
    assert st.flush(timeout=10.0) is True
    assert json.loads(victim.read_text("utf-8"))["messages"][-1]["content"] == "追加的一行"
    assert st.load("notes.meta", CHARACTER).messages[-1].content == "追加的一行"
