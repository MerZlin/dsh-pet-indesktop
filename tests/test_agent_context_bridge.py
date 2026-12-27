# -*- coding: utf-8 -*-
"""Personal Agent v1-beta：文件识别结果回写主对话会话（V1B-1）。

链路口径（spec §3.1）：解读结果不接工具、不做每轮 system 注入，而是像主动识屏
一样写成主会话里的一问一答，让之后的 agent 从 history 天然看见它。

本文件覆盖：
- 选第一条**非文件解读**会话；只有解读会话时新建普通会话；
- marker 只留 basename、最多 3 个、总长 ≤120；摘要只取前 800 字符；
- 回调缺失/抛异常/开关关闭都静默跳过，绝不影响解读结果冒泡；
- 回写只发生在 ``_on_finished``，不在解读请求进行中；
- 「文件解读：」标题前缀只有一个来源。
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from tests.helpers.chat_transport import wait_until

from pet.chat.models import ChatMessage, ChatSettings, ChatSession, ProviderConfig
from pet.chat.session_store import SessionStore
from pet.config import Config
from pet.file_digest import FILE_DIGEST_UNTRUSTED_HEAD
from pet.file_interpret import (
    FileInterpretController,
    build_file_digest_marker,
    clip_file_digest,
)


def _qapp():
    return QApplication.instance() or QApplication([])


def _settings(api_key: str = "sk-x") -> ChatSettings:
    provider = ProviderConfig.from_dict("test", {"model": "test-model", "api_key": api_key})
    return ChatSettings(
        active_provider="test",
        default_system_prompt="sys-prompt",
        providers={"test": provider},
    )


class _FakeWin(QWidget):
    """控制器只消费窗的公共面：cfg + 气泡/提醒记录。"""

    def __init__(self, tmp_path, *, data: dict | None = None, on_file_digest=None):
        super().__init__()
        self._data = {
            "character": "shenshen",
            "file_interpret": {"enabled": True, "progress_interval_seconds": 15.0},
            **(data or {}),
        }
        self.cfg = SimpleNamespace(
            dir=tmp_path,
            instance_id="",
            get=lambda k, d=None: self._data.get(k, d),
            chat_settings=lambda: _settings(),
            resolve_api_key=lambda p: p.api_key,
        )
        self.on_file_digest = on_file_digest
        self.alerts: list[tuple[str, dict]] = []
        self.resolved: list[str] = []
        self.bubbles: list[str] = []

    def show_alert(self, text, **kwargs):
        self.alerts.append((text, kwargs))

    def resolve_alert(self, alert_id):
        self.resolved.append(alert_id)

    def show_bubble(self, text, duration_ms=3200, subtitle=None, **kwargs):
        self.bubbles.append(str(text))


class FakeChatService(QObject):
    started = Signal(str)
    delta = Signal(str, str)
    finished = Signal(str, str)
    error = Signal(str, str)
    stopped = Signal(str)

    busy = False

    def __init__(self):
        super().__init__()
        self.sent = []

    def send(self, messages, config, request_id=None):
        rid = f"rid-{len(self.sent) + 1}"
        self.sent.append((messages, config))
        return rid

    def stop(self):
        pass


def _confirm(win: _FakeWin):
    return dict(win.alerts[-1][1]["buttons"])["解读"]


def _run_interpret(tmp_path, win):
    service = FakeChatService()
    controller = FileInterpretController(win, service_factory=lambda: service)
    note = tmp_path / "note.md"
    note.write_text("内容", encoding="utf-8")
    controller.offer([str(note)])
    _confirm(win)()
    return controller, service


# ---------------------------------------------------------------- 回写目标选择

def test_file_digest_synced_to_main_session_not_interpret_session(tmp_path, monkeypatch):
    """回写目标必须是主会话：**解读会话最新**（列表第一条）时也必须跳过它。

    构造顺序刻意让解读会话最后写入（``updated_at`` 最新）。旧用例把解读会话写在前，
    “取第一条非解读会话”于是永远命中第一条，过滤器形同虚设（v1-beta 三路盲审中 9）。
    """
    from pet.chat.agent_sync import append_to_main_session, FILE_INTERPRET_TITLE_PREFIX
    from pet.file_digest import FILE_DIGEST_UNTRUSTED_HEAD

    cfg = Config(base=tmp_path)
    cfg.save()
    config_dir = cfg.dir
    store = SessionStore(config_dir, "")
    clock_ticks = iter(f"2026-01-01T00:00:{i:02d}+00:00" for i in range(500))
    monkeypatch.setattr("pet.chat.session_store.utc_now", lambda: next(clock_ticks))
    char = "shenshen"
    main = store.create(char, "test", "sys")
    main.custom_title = "之前的闲聊"
    store.save(main)
    store.append_message(main, ChatMessage("user", "之前的话"))
    store.append_message(main, ChatMessage("assistant", "之前的回复"))

    interpret = store.create(char, "openai-main", "sys")
    interpret.custom_title = f"{FILE_INTERPRET_TITLE_PREFIX}a.txt"
    store.save(interpret)
    store.append_message(interpret, ChatMessage("user", "解读请求"))
    store.append_message(interpret, ChatMessage("assistant", "解读结果"))

    # 前提：解读会话确实排在最前，否则这个用例测不到过滤器。
    assert store.flush()
    assert store.list(char)[0].session_id == interpret.session_id

    marker = "[文件识别] 文件：a.txt（共 1 个）"
    ok = append_to_main_session(
        config_dir, "", char, marker, "这是摘要",
        skip_title_prefix=FILE_INTERPRET_TITLE_PREFIX,
    )
    assert ok is True

    by_id = {session.session_id: session for session in store.list(char)}
    target = by_id[main.session_id]
    assert [message.role for message in target.messages[-2:]] == ["user", "assistant"]
    assert target.messages[-2].content == marker
    # 摘要带固定一行转述标记（高 2）：它不是普通 assistant 输出。
    assert target.messages[-1].content.startswith(FILE_DIGEST_UNTRUSTED_HEAD)
    assert target.messages[-1].content.endswith("这是摘要")
    assert all(marker not in message.content for message in by_id[interpret.session_id].messages)


def test_digest_sync_falls_back_to_new_session_when_only_interpret_exists(tmp_path):
    from pet.chat.agent_sync import append_to_main_session, FILE_INTERPRET_TITLE_PREFIX

    cfg = Config(base=tmp_path)
    cfg.save()
    config_dir = cfg.dir
    store = SessionStore(config_dir, "")
    char = "shenshen"
    interpret = store.create(char, "test", "sys")
    interpret.custom_title = f"{FILE_INTERPRET_TITLE_PREFIX}a.txt"
    store.save(interpret)
    store.append_message(interpret, ChatMessage("user", "解读请求"))

    ok = append_to_main_session(
        config_dir, "", char, "[文件识别] 文件：a.txt（共 1 个）", "摘要",
        skip_title_prefix=FILE_INTERPRET_TITLE_PREFIX,
    )
    assert ok is True
    sessions = store.list(char)
    assert len(sessions) == 2
    fresh = next(item for item in sessions if not item.custom_title.startswith(FILE_INTERPRET_TITLE_PREFIX))
    assert fresh.custom_title == ""
    assert fresh.provider_id == "openai-main"
    assert [message.role for message in fresh.messages] == ["user", "assistant"]


def _write_session_file(folder: Path, session: ChatSession, mtime: float) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session.session_id}.json"
    path.write_text(json.dumps(session.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def test_main_session_probe_skips_list_and_stops_at_first_hit(tmp_path, monkeypatch):
    """选主会话按 mtime 倒序逐个轻量探测：不全量 list()、不全量解析（中 7）。

    旧实现 ``store.list(character_id)`` 在 GUI 线程里反序列化**全部**会话（实测 40 个
    945 ms、80 个 2027 ms），把桌宠动画冻住。这里用探针锁死：list 一次都不许调，
    真正解析的只有最后选中的那一条。
    """
    from pet.chat.agent_sync import append_to_main_session, FILE_INTERPRET_TITLE_PREFIX

    cfg = Config(base=tmp_path)
    cfg.save()
    char = "shenshen"
    folder = Path(cfg.dir) / "sessions" / char
    base_ts = 1_700_000_000.0
    for index in range(40):
        session = ChatSession.create(char, "test", "sys")
        session.session_id = f"s{index:02d}"
        # 最新的两条是文件解读会话（过滤器必须跳过），第三条才是主会话。
        session.custom_title = (f"{FILE_INTERPRET_TITLE_PREFIX}f{index}.txt"
                                if index >= 38 else f"闲聊 {index}")
        session.messages = [ChatMessage("user", f"旧消息 {index}")]
        _write_session_file(folder, session, base_ts + index)

    def _no_list(*_args, **_kwargs):
        raise AssertionError("选主会话不许走 SessionStore.list()（全量解析）")

    loads: list[str] = []
    real_load = SessionStore.load

    def _counting_load(self, session_id, character_id=None):
        loads.append(session_id)
        return real_load(self, session_id, character_id)

    monkeypatch.setattr(SessionStore, "list", _no_list)
    monkeypatch.setattr(SessionStore, "load", _counting_load)

    ok = append_to_main_session(
        cfg.dir, "", char, "[文件识别] 文件：a.txt（共 1 个）", "摘要",
        skip_title_prefix=FILE_INTERPRET_TITLE_PREFIX,
    )
    assert ok is True
    # 只解析了被选中的那一条（探针 + append_messages 内部各一次），一条别的都没读。
    assert set(loads) == {"s37"}, loads

    assert SessionStore(cfg.dir, "").flush(timeout=10)
    saved = json.loads((folder / "s37.json").read_text(encoding="utf-8"))
    assert saved["messages"][-2]["content"] == "[文件识别] 文件：a.txt（共 1 个）"
    assert "摘要" in saved["messages"][-1]["content"]
    assert (folder / "s38.json").is_file() and (folder / "s39.json").is_file()


def test_new_main_session_uses_global_chat_config_for_slot_identity(tmp_path):
    """slot 身份新建主会话时 provider / 系统提示取主配置，不取档案里的陈旧副本（中 6）。"""
    from pet.chat.agent_sync import append_to_main_session, FILE_INTERPRET_TITLE_PREFIX

    cfg = Config(base=tmp_path)
    cfg.save()
    raw = json.loads(cfg.path.read_text(encoding="utf-8"))
    raw["chat"] = {"active_provider": "global-provider", "default_system_prompt": "全局人设"}
    cfg.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    # 档案快照里放另一套聊天配置：旧实现读 ``config-slot-1.json``，于是落种了陈旧值。
    (Path(cfg.dir) / "config-slot-1.json").write_text(json.dumps({
        "chat": {"active_provider": "stale-provider", "default_system_prompt": "档案里的陈旧人设"},
    }, ensure_ascii=False), encoding="utf-8")

    ok = append_to_main_session(
        cfg.dir, "slot-1", "shenshen", "[文件识别] 文件：a.txt（共 1 个）", "摘要",
        skip_title_prefix=FILE_INTERPRET_TITLE_PREFIX,
    )
    assert ok is True
    store = SessionStore(cfg.dir, "slot-1")
    sessions = store.list("shenshen")
    assert len(sessions) == 1
    assert sessions[0].provider_id == "global-provider"
    assert sessions[0].system_prompt == "全局人设"


def test_digest_sync_falls_back_to_session_file_when_chat_window_busy(tmp_path, caplog):
    """聊天窗开着但正在生成回答：摘要改写入会话文件 + 留日志，不许静默丢失（中 3）。"""
    from pet.app import PetInstance

    cfg = Config(base=tmp_path)
    cfg.save()

    class _Shell:
        enable_chat = True
        chat_build_capable = True
        _instances = ()
        _decode_hub = None

    owner = PetInstance(_Shell(), cfg)
    attempts = []

    class _BusyWindow:
        service = SimpleNamespace(busy=True)

        def append_look_sync(self, user_text, reply):
            attempts.append((user_text, reply))
            return False

    owner.chat_window = _BusyWindow()
    with caplog.at_level(logging.WARNING):
        owner.sync_file_digest_to_chat("[文件识别] 文件：a.txt（共 1 个）", "这是摘要")

    assert attempts, "窗口应当先被尝试过（界面即时刷新优先）"
    assert attempts[0][1].startswith(FILE_DIGEST_UNTRUSTED_HEAD)
    assert any("会话文件" in record.getMessage() for record in caplog.records), caplog.text

    store = SessionStore(cfg.dir, getattr(cfg, "instance_id", ""))
    assert store.flush(timeout=10)
    sessions = store.list("shenshen")
    assert sessions, "busy 时摘要最终必须落进会话文件"
    last = sessions[0].messages[-1]
    assert last.role == "assistant"
    assert "这是摘要" in last.content


def test_main_session_pick_uses_submit_order_not_pending_dict_position(tmp_path, monkeypatch):
    """复核 F3：pending 里 A→B→A 的提交序下必须选中 A（最后提交的那条）。

    同一会话再次提交只更新 payload、不移动字典键位置：旧实现逆序遍历 pending，
    于是把 B 当成「最近活动」，摘要就写进了错的主会话。这里让三条提交同时停在
    pending 里（写盘卡住），再按提交序号判定。
    """
    from pet.chat import session_store as ss
    from pet.chat.agent_sync import FILE_INTERPRET_TITLE_PREFIX, _main_session

    cfg = Config(base=tmp_path)
    cfg.save()
    entered = threading.Event()
    release = threading.Event()
    orig_write = ss._atomic_write

    def stuck_write(path, payload):
        entered.set()
        assert release.wait(timeout=10.0), "测试释放信号未到达"
        return orig_write(path, payload)

    monkeypatch.setattr(
        ss, "_registry",
        ss._WriterRegistry(lambda root: ss._AsyncWriter(root, write=stuck_write)))

    store = SessionStore(cfg.dir, "")
    char = "shenshen"
    first = store.create(char, "test", "sys")
    first.custom_title = "会话A"
    second = store.create(char, "test", "sys")
    second.custom_title = "会话B"
    try:
        store.save(first)
        assert entered.wait(timeout=5.0), "卡住的写盘未在时限内开始"
        store.save(second)
        store.save(first)  # 再次提交 A：最新活动是 A

        # 前提：字典键位置与提交顺序相反（旧实现据此选错），否则用例测不到缺陷。
        folder = store.root / char
        assert [path.stem for path in ss._pending_for_dir(store.root, folder)][-1] == second.session_id

        picked = _main_session(store, char, FILE_INTERPRET_TITLE_PREFIX)
        assert picked is not None
        assert picked.session_id == first.session_id
    finally:
        release.set()
        store.flush(timeout=10)


def _pump_until(predicate, budget=10.0):
    import time

    app = _qapp()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.mark.parametrize("module_name", ["pet.chat.widgets", "pet.chat.legacy_widgets"])
def test_retry_after_failed_generation_keeps_busy_digest(tmp_path, module_name):
    """复核 F2：busy 期间落盘的摘要不被「生成失败→重试」的整会话 save 覆盖。

    真实 ChatWindow + ChatService + SessionStore + 受控 provider：第一条请求挂在
    provider 上（窗口 busy）→ app 层走落盘回退把摘要写进会话文件 → provider 失败
    → 用户点重试 → ``_begin_generation`` 曾用旧内存快照整会话覆盖，把摘要抹掉。
    修复后保存前先吸收外部追加，摘要必须仍在盘上。modern 与 legacy 两个窗口同测。
    """
    import importlib

    from pet.app import PetInstance

    module = importlib.import_module(module_name)
    app = _qapp()

    class _Provider:
        """受控 provider：第一次调用卡住（保持 busy），之后立即失败。"""

        def __init__(self):
            self.calls = 0
            self.gate = threading.Event()

        def stream(self, messages, config, cancel):
            self.calls += 1
            if self.calls == 1:
                self.gate.wait(timeout=10.0)
            raise RuntimeError("provider 挂了")
            yield ""  # 生成器：异常在第一次 next() 时抛出，由 worker 转成 failed 信号

    cfg = Config(base=tmp_path)
    cfg.save()
    cfg.set("character", "shenshen")
    cfg.save()

    provider = _Provider()
    window = module.ChatWindow(cfg, "shenshen")
    window.service.provider = provider

    class _Shell:
        enable_chat = True
        chat_build_capable = True
        _instances = ()
        _decode_hub = None

    owner = PetInstance(_Shell(), cfg)
    owner.chat_window = window
    session_id = window.session.session_id
    try:
        window.input.setPlainText("你好")
        window.send_message()
        assert window.service.busy, "受控 provider 卡住期间窗口必须是 busy"

        owner.sync_file_digest_to_chat("[文件识别] 文件：a.txt（共 1 个）", "摘要正文")
        assert window.store.flush(timeout=10)
        on_disk = window.store.load(session_id, "shenshen")
        assert "摘要正文" in "\n".join(item.content for item in on_disk.messages)

        # provider 失败 → 窗口回到就绪态（用户看到重试按钮）
        provider.gate.set()
        assert _pump_until(lambda: not window.service.busy)
        assert _pump_until(lambda: window._active_request_id is None)

        window.retry_last()
        assert _pump_until(lambda: provider.calls >= 2)
        assert _pump_until(lambda: not window.service.busy)
        assert _pump_until(lambda: window._active_request_id is None)
        assert window.store.flush(timeout=10)

        saved = window.store.load(session_id, "shenshen")
        texts = "\n".join(item.content for item in saved.messages)
        assert "摘要正文" in texts, "重试的整会话保存把 busy 期间落盘的摘要覆盖掉了"
        assert "摘要正文" in "\n".join(item.content for item in window.session.messages)
    finally:
        provider.gate.set()
        window.service.shutdown()
        window.close()
        app.processEvents()


def test_screen_look_sync_persists_when_chat_window_never_opened(tmp_path):
    """聊天窗从未打开时的识屏问答落盘：身份取本窗配置，不碰不存在的身份方法。

    同族缺陷：``sync_look_to_chat`` 的回退分支曾调 ``self._identity_config()``
    （只在 AppShell 上存在），异常被吞掉后果是问答一条都没写进会话。
    """
    from pet.app import PetInstance

    cfg = Config(base=tmp_path)
    cfg.save()
    cfg.set("character", "shenshen")
    cfg.save()

    class _Shell:
        enable_chat = True
        chat_build_capable = True
        _instances = ()
        _decode_hub = None

    owner = PetInstance(_Shell(), cfg)
    owner.chat_window = None
    owner.sync_look_to_chat("[看看屏幕] 前台窗口：测试", "屏幕分析结果")

    store = SessionStore(cfg.dir, getattr(cfg, "instance_id", ""))
    assert store.flush(timeout=10)
    sessions = store.list("shenshen")
    assert sessions
    assert [message.role for message in sessions[0].messages[-2:]] == ["user", "assistant"]
    assert sessions[0].messages[-1].content == "屏幕分析结果"


# ---------------------------------------------------------------- marker / 摘要长度
def test_digest_marker_has_no_directory_and_is_clipped():
    names = [
        r"C:\Users\me\secret\a.txt",
        r"C:\Users\me\secret\b.md",
        r"C:\Users\me\secret\c.py",
        r"C:\Users\me\secret\d.json",
        r"C:\Users\me\secret\e.log",
    ]
    marker = build_file_digest_marker(names)
    assert marker.startswith("[文件识别] 文件：")
    assert "a.txt" in marker and "b.md" in marker
    assert "Users" not in marker and "secret" not in marker
    assert "共 5 个" in marker
    assert len(marker) <= 120

    long_marker = build_file_digest_marker(["x" * 200 + ".txt"])
    assert len(long_marker) <= 120

    assert clip_file_digest("短") == "短"
    clipped = clip_file_digest("字" * 801)
    assert len(clipped) == 801  # 800 个正文 + 一个省略号
    assert clipped.endswith("…")


# ---------------------------------------------------------------- 回写回调解耦

def test_digest_sync_skipped_when_callback_missing_or_raises(tmp_path):
    _qapp()
    calls: list[tuple[str, str]] = []

    missing = _FakeWin(tmp_path, on_file_digest=None)
    controller, service = _run_interpret(tmp_path, missing)
    service.finished.emit("rid-1", "解读完成摘要")
    assert wait_until(lambda: controller._state == "idle")
    assert any("解读完成" in bubble for bubble in missing.bubbles)
    assert calls == []
    controller._heartbeat.stop()

    def boom(_marker, _digest):
        calls.append(("called", "boom"))
        raise RuntimeError("回写炸了")

    raising = _FakeWin(tmp_path, on_file_digest=boom)
    controller2, service2 = _run_interpret(tmp_path, raising)
    service2.finished.emit("rid-1", "解读完成摘要")
    assert wait_until(lambda: controller2._state == "idle")
    assert any("解读完成" in bubble for bubble in raising.bubbles)
    assert calls == [("called", "boom")]
    controller2._heartbeat.stop()


def test_digest_sync_disabled_by_config(tmp_path):
    _qapp()
    calls: list[tuple[str, str]] = []
    win = _FakeWin(
        tmp_path,
        data={"file_interpret": {"enabled": True, "sync_digest_to_chat": False}},
        on_file_digest=lambda marker, digest: calls.append((marker, digest)),
    )
    controller, service = _run_interpret(tmp_path, win)
    service.finished.emit("rid-1", "解读完成摘要")
    assert wait_until(lambda: controller._state == "idle")
    assert calls == []
    assert any("解读完成" in bubble for bubble in win.bubbles)
    controller._heartbeat.stop()


def test_digest_sync_does_not_run_in_interpret_worker(tmp_path):
    _qapp()
    calls: list[tuple[str, str]] = []
    win = _FakeWin(
        tmp_path,
        on_file_digest=lambda marker, digest: calls.append((marker, digest)),
    )
    controller, service = _run_interpret(tmp_path, win)
    # 请求进行中（interpret worker 尚未回来）：一条都不许写
    assert service.sent
    assert calls == []
    service.delta.emit("rid-1", "部分")
    assert calls == []
    service.finished.emit("rid-1", "这是摘要")
    assert wait_until(lambda: controller._state == "idle")
    assert len(calls) == 1
    marker, digest = calls[0]
    assert marker == "[文件识别] 文件：note.md（共 1 个）"
    assert digest == "这是摘要"
    controller._heartbeat.stop()


# ---------------------------------------------------------------- 标题前缀单一来源

def test_file_interpret_title_prefix_is_single_source_of_truth(tmp_path):
    from pet.chat.agent_sync import FILE_INTERPRET_TITLE_PREFIX

    assert FILE_INTERPRET_TITLE_PREFIX == "文件解读："
    source = inspect.getsource(FileInterpretController._start)
    assert "FILE_INTERPRET_TITLE_PREFIX" in source
    assert "文件解读：" not in source

    _qapp()
    win = _FakeWin(tmp_path)
    controller, _service = _run_interpret(tmp_path, win)
    store = SessionStore(tmp_path, "")
    sessions = store.list("shenshen")
    assert sessions[0].custom_title.startswith(FILE_INTERPRET_TITLE_PREFIX)
    controller._heartbeat.stop()


# ------------------------------------------------- 复核 R2：连续重试的提示词锚点

@pytest.mark.parametrize("module_name", ["pet.chat.widgets", "pet.chat.legacy_widgets"])
def test_retry_twice_keeps_first_prompt_verbatim(tmp_path, monkeypatch, module_name):
    """复核 R2 P2：两次失败重试后实际请求的 messages 与首次发送逐字一致。

    首次重试把 busy 期间落盘的 marker+摘要吸收进内存（``absorbed=2``）；第二次重试
    ``absorbed=0`` 而会话尾部已经是摘要——旧实现按「本次吸收条数」回退 1 条，把摘要
    当成待答用户消息：``turn_id`` 指向摘要、提示词变成 system+U+M+U。锚点改成
    「本轮用户消息的 message_id」，跨重试不变。
    """
    import copy
    import importlib

    from pet.app import PetInstance

    module = importlib.import_module(module_name)
    app = _qapp()

    turns = []
    real_build_messages = module.PromptBuilder.build_messages
    # system 末尾的时间块（PromptBuilder 的 `now`）按分钟变化：不冻结的话，首次发送
    # 落在 16:39、重试落在 16:40 就会让下面的「逐字一致」在跨分钟那一刻假红——差的
    # 只是时间戳，而这条用例要钉的是提示词锚点本身。把 now 冻结在首次发送之前的那
    # 一刻，三次调用显式注入同一个值；被比较的仍是完整 messages 逐字段全等。
    frozen_now = datetime.now().astimezone()

    def _build_messages(self, *args, **kwargs):
        # AI 对话在 4.5 已不再构造 AgentRuntime；本轮锚点改由 PromptBuilder 的
        # `roleplay_turn_id` 观察（同一个 turn_id，同样是重试不漂移的判据）。
        turns.append(kwargs.get("roleplay_turn_id"))
        kwargs["now"] = frozen_now
        return real_build_messages(self, *args, **kwargs)

    monkeypatch.setattr(module.PromptBuilder, "build_messages", _build_messages)

    class _Provider:
        """受控 provider：第一次挂住（保持 busy），之后每次都失败（用户看到重试）。"""

        def __init__(self):
            self.calls = []
            self.gate = threading.Event()

        def stream(self, messages, config, cancel):
            self.calls.append(copy.deepcopy(messages))
            if len(self.calls) == 1:
                self.gate.wait(timeout=10.0)
            raise RuntimeError("provider 挂了")
            yield ""  # 生成器：异常在第一次 next() 时抛出，由 worker 转成 failed 信号

    cfg = Config(base=tmp_path)
    cfg.save()
    cfg.set("character", "shenshen")
    cfg.save()

    provider = _Provider()
    window = module.ChatWindow(cfg, "shenshen")
    window.service.provider = provider

    class _Shell:
        enable_chat = True
        chat_build_capable = True
        _instances = ()
        _decode_hub = None

    owner = PetInstance(_Shell(), cfg)
    owner.chat_window = window
    session_id = window.session.session_id
    try:
        window.input.setPlainText("原始问题")
        window.send_message()
        assert window.service.busy, "受控 provider 卡住期间窗口必须是 busy"
        turn_user_id = window.session.messages[-1].message_id

        # busy 期间文件摘要经 app 层写进同一会话文件（外部追加 marker M + 摘要 D）
        owner.sync_file_digest_to_chat("[文件识别] 文件：a.txt（共 1 个）", "摘要正文")
        assert window.store.flush(timeout=10)

        provider.gate.set()
        assert _pump_until(lambda: not window.service.busy)
        assert _pump_until(lambda: window._active_request_id is None)

        window.retry_last()
        assert _pump_until(lambda: len(provider.calls) >= 2)
        assert _pump_until(lambda: not window.service.busy)
        assert _pump_until(lambda: window._active_request_id is None)

        window.retry_last()
        assert _pump_until(lambda: len(provider.calls) >= 3)
        assert _pump_until(lambda: not window.service.busy)
        assert _pump_until(lambda: window._active_request_id is None)
        assert window.store.flush(timeout=10)

        assert len(provider.calls) == 3
        assert provider.calls[1] == provider.calls[0], "首次重试的请求体与首次发送不一致"
        assert provider.calls[2] == provider.calls[0], "第二次重试的请求体漂移了"
        assert turns == [turn_user_id] * 3, f"turn 锚点漂移: {turns}"
        body = json.dumps(provider.calls[2], ensure_ascii=False)
        assert "摘要正文" not in body and "文件识别" not in body, body

        # 摘要仍然在内存与盘上，供之后的回合看见
        saved = window.store.load(session_id, "shenshen")
        assert "摘要正文" in "\n".join(item.content for item in saved.messages)
        assert "摘要正文" in "\n".join(
            item.content for item in window.session.messages)
    finally:
        provider.gate.set()
        window.service.shutdown()
        window.close()
        app.processEvents()


# ------------------------------------ 复核 R2：待写项与已落盘会话混排（不许给 pending inf）

def test_disk_activity_outranks_older_pending_snapshot(tmp_path, monkeypatch):
    """复核 R2 P3：已落盘的较新会话不能被「还挂在 pending 里的旧提交」顶掉。

    旧实现给待写项 ``float("inf")``——"没落盘的一定更新"：只要有一条更旧的提交还
    挂在 pending 里，它就把刚落盘的较新会话压下去，摘要写进错的会话。现在待写项带
    提交时刻、已落盘文件取活动时刻，同一个时钟口径下更旧的那条自然排后面。
    """
    from types import SimpleNamespace

    from pet.chat import session_store as ss
    from pet.chat.agent_sync import FILE_INTERPRET_TITLE_PREFIX, _main_session

    release = threading.Event()
    entered = threading.Event()

    store = ss.SessionStore(tmp_path)
    a = store.create("char", "p", "sys")
    b = store.create("char", "p", "sys")

    def blocked_write(path, payload):
        entered.set()
        assert release.wait(timeout=10.0)
        ss._atomic_write(path, payload)

    registry = ss._WriterRegistry(
        lambda root: ss._AsyncWriter(root, write=blocked_write))
    monkeypatch.setattr(ss, "_registry", registry)
    try:
        # B 的提交时刻固定在 2 分钟前（写盘还挂着 → 一直停在 pending 里）。
        past = time.time() - 120
        monkeypatch.setattr(
            ss, "time", SimpleNamespace(time=lambda: past, monotonic=time.monotonic))
        store.save(b)
        assert entered.wait(timeout=5.0), "B 的写盘未在时限内卡住"
        monkeypatch.setattr(ss, "time", time)  # 恢复真实时钟

        # A 的活动更晚：它已经落盘（本进程 writer 没写过它，读侧走 mtime 兜底）。
        path_a = store.root / "char" / f"{a.session_id}.json"
        ss._atomic_write(
            path_a, json.dumps(a.to_dict(), ensure_ascii=False, indent=2).encode("utf-8"))
        path_b = store.root / "char" / f"{b.session_id}.json"
        assert path_a.is_file() and not path_b.is_file()

        pending = ss._pending_activity_for_dir(store.root, store.root / "char")
        assert [path.stem for _at, _seq, path, _payload in pending] == [b.session_id]

        picked = _main_session(store, "char", FILE_INTERPRET_TITLE_PREFIX)
        assert picked is not None
        assert picked.session_id == a.session_id, "更旧的 pending 顶掉了刚落盘的会话"
    finally:
        release.set()
        assert store.flush(timeout=10)


def test_main_session_pick_follows_last_submit_across_drain(tmp_path, monkeypatch):
    """复核 R2 P3：A→B→A 之后无论「边写边读」还是「全部落盘」都必须选 A。

    三个时刻各断言一次：①两条都 pending；②A 的第一笔已落盘、旧 B 的写盘还挂着
    （复核描述的混合态）；③全部落盘（这时只按落盘顺序/mtime 判，worker 必须按提交
    序号升序消费才不会让更旧的 B 写成"最新"）。
    """
    from pet.chat import session_store as ss
    from pet.chat.agent_sync import FILE_INTERPRET_TITLE_PREFIX, _main_session

    a_entered = threading.Event()
    release_a = threading.Event()
    b_entered = threading.Event()
    release_b = threading.Event()
    a_writes = []

    store = ss.SessionStore(tmp_path)
    a = store.create("char", "p", "sys")
    b = store.create("char", "p", "sys")

    def gated_write(path, payload):
        if path.stem == b.session_id:
            b_entered.set()
            assert release_b.wait(timeout=10.0), "B 的释放信号未到达"
        else:
            a_writes.append((path, payload))
            if len(a_writes) == 1:
                a_entered.set()
                assert release_a.wait(timeout=10.0), "A 的释放信号未到达"
        ss._atomic_write(path, payload)

    registry = ss._WriterRegistry(lambda root: ss._AsyncWriter(root, write=gated_write))
    monkeypatch.setattr(ss, "_registry", registry)
    try:
        store.save(a)
        assert a_entered.wait(timeout=5.0), "A 的写盘未在时限内卡住"
        store.save(b)   # 更旧的提交 B
        store.save(a)   # A 才是最新活动
        assert _main_session(store, "char", FILE_INTERPRET_TITLE_PREFIX).session_id \
            == a.session_id, "① 两条都 pending 时按提交序号该选 A"

        release_a.set()  # A 的第一笔落盘，worker 接着去写 B（挂着）
        assert b_entered.wait(timeout=5.0), "B 的写盘未在时限内卡住"
        path_a = store.root / "char" / f"{a.session_id}.json"
        path_b = store.root / "char" / f"{b.session_id}.json"
        assert path_a.is_file() and not path_b.is_file(), "混合态：A 落盘、B 还 pending"
        assert _main_session(store, "char", FILE_INTERPRET_TITLE_PREFIX).session_id \
            == a.session_id, "② 混合态选了更旧的 B"

        release_b.set()
        assert store.flush(timeout=10)
        assert path_a.is_file() and path_b.is_file()
        assert ss._pending_activity_for_dir(store.root, store.root / "char") == []
        # 落盘顺序：A-v1 → B → A-v2，最后写的必须是 A（= 最后提交的那条）。
        # 写盘笔数按**会话文件**计：main 侧契约是「一次 save = 会话 + sidecar 一个
        # 原子 work item」，一次保存落两个文件，sidecar 是同一份数据的派生物，
        # 不算一次独立的会话写盘（照旧按文件数数会得到 4 而不是 2）。
        assert len([p for p, _payload in a_writes if p.suffix != ".meta"]) == 2
        assert _main_session(store, "char", FILE_INTERPRET_TITLE_PREFIX).session_id \
            == a.session_id, "③ 全部落盘后按落盘顺序该选 A"
    finally:
        release_a.set()
        release_b.set()
        assert store.flush(timeout=10)


def test_same_timestamp_keeps_last_submit_before_midway_and_after_drain(tmp_path, monkeypatch):
    """复核 R3 阻断项：固定时钟下同刻提交，三个时刻都必须选**最后提交**的那条。

    旧实现落盘时只记「提交时刻」，序号留在 worker 里没记账；读侧给磁盘候选填序号 0。
    同刻提交的两条会话在磁盘侧于是只能靠 session_id 兜底定序：排空前按提交序号选中
    ``a-newer``，排空后按 session_id 倒序改选 ``z-older``——同一份数据在"还没写完"
    与"已经写完"两种状态下给出相反答案。

    三个时刻各断言一次：①两条都 pending；②z-older 已落盘、a-newer 的写盘还挂着
    （边写边读）；③全部落盘（这时没有任何 pending 可借力，只能靠落盘时记下的序号，
    也是旧代码会红的那一步）。
    """
    from pet.chat import session_store as ss
    from pet.chat.agent_sync import FILE_INTERPRET_TITLE_PREFIX, _main_session

    entered = {"z-older": threading.Event(), "a-newer": threading.Event()}
    release = {"z-older": threading.Event(), "a-newer": threading.Event()}

    def gated_write(path, payload):
        gate = path.stem
        entered[gate].set()          # 已取到这份快照、正在写
        assert release[gate].wait(timeout=10.0), "写盘释放信号未到达"
        ss._atomic_write(path, payload)

    registry = ss._WriterRegistry(lambda root: ss._AsyncWriter(root, write=gated_write))
    monkeypatch.setattr(ss, "_registry", registry)
    # 固定时钟：两条提交的提交时刻**完全相等**，只有序号能分先后。
    monkeypatch.setattr(
        ss, "time", SimpleNamespace(time=lambda: 1000.0, monotonic=time.monotonic))
    store = ss.SessionStore(tmp_path)
    older = store.create("char", "p", "sys")
    older.session_id = "z-older"
    newer = store.create("char", "p", "sys")
    newer.session_id = "a-newer"
    try:
        store.save(older)
        assert entered["z-older"].wait(timeout=5.0), "z-older 的写盘未在时限内开始"
        store.save(newer)                             # 后提交：同刻，但序号更大
        assert _main_session(store, "char", FILE_INTERPRET_TITLE_PREFIX).session_id \
            == newer.session_id, "① 两条都 pending 时该按提交序号选 a-newer"

        release["z-older"].set()
        assert entered["a-newer"].wait(timeout=5.0), "a-newer 的写盘未在时限内开始"
        path_older = store.root / "char" / "z-older.json"
        path_newer = store.root / "char" / "a-newer.json"
        assert path_older.is_file() and not path_newer.is_file(), "混合态：z-older 落盘、a-newer 还挂着"
        assert _main_session(store, "char", FILE_INTERPRET_TITLE_PREFIX).session_id \
            == newer.session_id, "② 边写边读（z-older 落盘、a-newer 还 pending）该选 a-newer"

        release["a-newer"].set()
        assert store.flush(timeout=10)
        assert path_newer.is_file()
        written = ss._written_activity_for_dir(store.root, store.root / "char")
        assert [key[1] for key in written.values()] == [1, 2], (
            f"落盘账必须记下提交序号，同刻提交才分得清先后: {written}")
        assert ss._pending_activity_for_dir(store.root, store.root / "char") == []
        assert _main_session(store, "char", FILE_INTERPRET_TITLE_PREFIX).session_id \
            == newer.session_id, "③ 排空后仍该选最后提交的 a-newer"
    finally:
        for gate in release.values():
            gate.set()
        assert store.flush(timeout=10)


def test_written_activity_bills_the_written_snapshot_not_the_current_one(tmp_path, monkeypatch):
    """复核 R3 阻断项：落盘记账用**那份 payload 的** (时刻, 序号)，不是写完后的当前值。

    写入期间又来了新提交时 ``_pending_time`` / ``_pending_seq`` 已被推高；落盘成功后
    再去读这两张表，就把新提交的账记给了已经落盘的旧快照——磁盘上这条会话于是宣称
    自己比真实提交更新。所以 (时刻, 序号) 必须和 payload 在同一把锁里一起取出。
    """
    from pet.chat import session_store as ss

    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    release_second = threading.Event()

    def gated_write(path, payload):
        if payload == b"v1":
            first_entered.set()
            assert release_first.wait(timeout=10.0), "v1 的释放信号未到达"
        else:
            second_entered.set()
            assert release_second.wait(timeout=10.0), "v2 的释放信号未到达"
        ss._atomic_write(path, payload)

    clock = [1000.0]
    monkeypatch.setattr(
        ss, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    writer = ss._AsyncWriter(tmp_path, write=gated_write)
    path = tmp_path / "s.json"
    try:
        writer.submit(path, b"v1")
        assert first_entered.wait(timeout=5.0), "v1 的写盘未在时限内卡住"
        clock[0] = 2000.0
        writer.submit(path, b"v2")        # 写入期间的新提交：时刻与序号都被推高
        release_first.set()
        assert second_entered.wait(timeout=5.0), "v2 的写盘未在时限内开始"
        # 此刻磁盘上只有 v1 的内容，账也必须是 v1 那笔（1000.0, 1）
        assert writer.written_activity(tmp_path)[path] == (1000.0, 1), (
            "落盘账记成了之后那笔提交的账: %r" % (writer.written_activity(tmp_path),))
        release_second.set()
        assert writer.flush(timeout=10)
        assert path.read_bytes() == b"v2"
        assert writer.written_activity(tmp_path)[path] == (2000.0, 2)
    finally:
        release_first.set()
        release_second.set()
        assert writer.close(timeout=10)
