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
from types import SimpleNamespace

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

from pet.chat.models import ChatMessage, ChatSettings, ProviderConfig
from pet.chat.session_store import SessionStore
from pet.config import Config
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

def test_file_digest_synced_to_main_session_not_interpret_session(tmp_path):
    from pet.chat.agent_sync import append_to_main_session, FILE_INTERPRET_TITLE_PREFIX

    cfg = Config(base=tmp_path)
    cfg.save()
    config_dir = cfg.dir
    store = SessionStore(config_dir, "")
    char = "shenshen"
    interpret = store.create(char, "openai-main", "sys")
    interpret.custom_title = f"{FILE_INTERPRET_TITLE_PREFIX}a.txt"
    store.save(interpret)
    store.append_message(interpret, ChatMessage("user", "解读请求"))
    store.append_message(interpret, ChatMessage("assistant", "解读结果"))
    main = store.create(char, "test", "sys")
    main.custom_title = "之前的闲聊"
    store.save(main)
    store.append_message(main, ChatMessage("user", "之前的话"))
    store.append_message(main, ChatMessage("assistant", "之前的回复"))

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
    assert target.messages[-1].content == "这是摘要"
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
    assert any("解读完成" in bubble for bubble in missing.bubbles)
    assert calls == []
    controller._heartbeat.stop()

    def boom(_marker, _digest):
        calls.append(("called", "boom"))
        raise RuntimeError("回写炸了")

    raising = _FakeWin(tmp_path, on_file_digest=boom)
    controller2, service2 = _run_interpret(tmp_path, raising)
    service2.finished.emit("rid-1", "解读完成摘要")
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
