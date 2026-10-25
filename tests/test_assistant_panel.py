# -*- coding: utf-8 -*-
"""助手面板（S4）：能真正对话与干活的那个窗口。

本文件用**假 service**（与 `ChatService` 同名的信号 + 一个假 worker）驱动面板，
不跑线程、不联网：流式正文、reasoning 折叠（过凭据闸）、工具状态行、三种终态、
关闭收口都在这里钉住。

面板必须满足的四条硬要求（设计稿 §7.2）：
- 顶部常驻：模型名、工作区、权限状态；
- 中间：消息区（含执行卡片挂载点）；左侧：助手会话列表 + 新建；底部：输入；
- reasoning 折叠标题是「思考中… / 思考过程」，正文过 `safe_reasoning`；
- 失败/被拒**照实显示**，不许卖萌遮盖。
"""

from __future__ import annotations

import gc
import os
import threading
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Qt, Signal  # noqa: E402
from PySide6.QtGui import QFontMetrics, QGuiApplication  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import shiboken6  # noqa: E402

from pet.agent_exec import confirm as confirm_module  # noqa: E402
from pet.agent_exec import coordinator as coordinator_module  # noqa: E402
from pet.agent_exec import job  # noqa: E402
from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import chrome as asst_chrome  # noqa: E402
from pet.assistant import live_panels  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.chat.activity_view import (  # noqa: E402
    THINKING_DONE_TITLE_TEXT,
    THINKING_TITLE_TEXT,
)
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.agent_exec_harness import (  # noqa: E402
    PYTHON,
    SLOW,
    GatedPort,
    make_coordinator,
    run_in_thread,
    submission,
)

app = QApplication.instance() or QApplication([])


def _pump_deferred() -> None:
    for _ in range(3):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()


def _pump_until(predicate, budget: float = 2.0) -> bool:
    """面板里有 80ms 的思考面板刷新节流，断言前要把事件循环跑够。"""
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _FakeWorker(QObject):
    """QThread 的最小替身：`release_window_when_idle` 只认 `finished` 与 `isRunning`。"""

    finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.running = False

    def isRunning(self) -> bool:  # noqa: N802 (QThread 命名)
        return self.running

    def wait(self, _ms=0) -> bool:
        return True


class _FakeService(QObject):
    """`ChatService` 的信号面替身：测试自己决定什么时候发什么。"""

    started = Signal(str)
    delta = Signal(str, str)
    finished = Signal(str, str)
    error = Signal(str, str)
    stopped = Signal(str)
    activity = Signal(str, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.sent: list = []
        self.worker = _FakeWorker()
        self._workers = [self.worker]
        self.stopped_calls = 0
        self.detached = False

    # ---- ChatService 的公共面（面板只用到这几个） ----
    def send(self, messages, config, request_id=None):
        self.sent.append((list(messages), config, request_id))
        return request_id

    def stop(self):
        # 与真实实现同语义：**只取消**，worker 退不退由线程自己决定
        self.stopped_calls += 1

    def detach(self):
        self.detached = True

    def has_running_workers(self) -> bool:
        return self.worker.isRunning()

    def shutdown(self):
        self.stop()
        return not self.worker.isRunning()


class _FakePet(QWidget):
    """桌宠宿主替身（`PetInstance.open_assistant` 只是拿它当 owner）。"""

    def __init__(self) -> None:
        super().__init__()
        self.position_listeners: list = []

    def visible_content_rect(self):
        return self.geometry()

    def add_position_listener(self, listener) -> None:
        if listener not in self.position_listeners:
            self.position_listeners.append(listener)

    def remove_position_listener(self, listener) -> None:
        if listener in self.position_listeners:
            self.position_listeners.remove(listener)

    def set_chat_status(self, state: str, text: str = "") -> None:
        pass

    def set_bubble_suppressed(self, on: bool) -> None:
        pass


def _panel(tmp_path, **kwargs):
    cfg = Config(base=tmp_path)
    service = _FakeService()
    panel = asst_panel.AssistantPanel(cfg, service=service, **kwargs)
    return panel, service, cfg


def _last_bubble(panel):
    return panel._bubbles[-1]


def _text_of(panel) -> str:
    return _last_bubble(panel).text()


def _send(panel, service, text="做件事"):
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    return rid


# ------------------------------------------------------------------ 构造与常驻信息
def test_panel_is_constructible_offscreen_and_uses_its_own_object_name(tmp_path):
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.objectName() == "assistant-window"
        assert panel.windowTitle() == "肥鱼助手"
        assert panel.conversation is not None and panel.session_list is not None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_header_shows_the_workspace_and_keeps_the_model_in_the_tooltip(tmp_path):
    """顶部只留**工作区**这一项事实（复审 P2：模型名对普通用户没有价值）。

    模型名没有丢：它和执行说明一起挂在同一行的 tooltip 上，想查的人悬停就能看到。
    """
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_enabled", False)
        cfg.set("chat_agent_exec", False)
        panel.refresh_status()
        header = panel.status_text()
        assert "工作区" in header and "只读" in header
        assert "模型" not in header, "顶栏不再摆模型名"
        assert "权限" not in header, "顶部的警句式『权限 …』已经撤掉"
        assert header == panel.status_label.text()
        assert cfg.chat_settings().active_config.model in panel.status_label.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_header_follows_permission_changes(tmp_path):
    """顶部只有事实：写能力关掉才出现「只读」；「每次都要确认」改成悬停说明。"""
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_exec", True)
        panel.refresh_status()
        assert "只读" not in panel.status_text()
        # 视觉第二版：细头不再常驻「命令需确认」chip，改用一行悬停说明
        assert not panel.chip_visible()
        assert "确认框" in panel.status_label.toolTip()

        cfg.set("chat_agent_write_enabled", False)
        panel.refresh_status()
        assert "只读" in panel.status_text()

        cfg.set("chat_agent_exec", False)
        panel.refresh_status()
        assert not panel.chip_visible()
        tooltip = panel.status_label.toolTip()
        assert "确认框" not in tooltip and "免确认" not in tooltip, (
            "执行关掉后不该再挂着执行确认的说明")
        # 只剩模型名那一行（P2 之后它只活在 tooltip 里）
        assert cfg.chat_settings().active_config.model in tooltip
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_default_header_carries_no_safety_wall(tmp_path):
    """出厂默认（能写 + 执行开）下一个字的安全警告都没有，也没有常驻 chip。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.refresh_status()
        header = panel.status_text()
        assert "只读" not in header and "警告" not in header and "风险" not in header
        assert "可写" not in header and "可执行" not in header
        assert not panel.chip_visible()
        # 细头里连这个控件都不存在（不是"藏起来"，是真的没有）
        assert panel.header.findChild(QWidget, "assistant-chip") is None
        assert not hasattr(panel, "exec_chip")
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 免确认执行徽标
# 红色小徽标只在「完全授权 + 执行能力开着」时出现：它是**用户自己的选择**的可见回声，
# 不是安全警句墙（默认态一个控件都不加回）。`chip_visible()` 保持恒 False 不变。

def _badge(panel):
    return panel.header.findChild(QWidget, "assistantExecTrustBadge")


def test_the_trust_badge_shows_only_under_always_plus_exec(tmp_path):
    panel, _, cfg = _panel(tmp_path)
    try:
        panel.refresh_status()
        badge = _badge(panel)
        assert badge is not None, "徽标控件要在细头里（默认隐藏）"
        assert badge.isHidden(), "默认（逐条确认）什么都不加"
        assert badge.text() == "免确认执行"
        assert not panel.chip_visible(), "既有裁决：细头不常驻「命令需确认」chip"

        # 徽标读的是**运行态发布过**的档位（P0-1）：只改内存不落盘不算授权，
        # 所以这里走一次真实保存——与生产路径（抽屉即时写盘成功才发布）同一件事。
        cfg.set("chat_agent_exec_trust_mode", "always")
        assert cfg.save() is True
        panel.refresh_status()
        assert not badge.isHidden(), "完全授权 + 执行开着 → 徽标出现"
        assert badge.toolTip()
        assert "记录" in badge.toolTip() or "免确认" in badge.toolTip()

        cfg.set("chat_agent_exec", False)
        panel.refresh_status()
        assert badge.isHidden(), "执行能力关掉 → 徽标必须消失（否则它在说一件做不到的事）"

        cfg.set("chat_agent_exec", True)
        cfg.set("chat_agent_exec_trust_mode", "confirm")
        assert cfg.save() is True
        panel.refresh_status()
        assert badge.isHidden()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_trust_badge_opens_the_settings_drawer(tmp_path):
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_exec_trust_mode", "always")
        assert cfg.save() is True
        panel.refresh_status()
        badge = _badge(panel)
        badge.clicked.emit()
        app.processEvents()
        assert panel.drawer_page() == "settings"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 一个回合
def test_send_message_persists_the_user_turn_in_the_assistant_namespace(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service, "帮我看看下载")
        messages, provider_config, _rid = service.sent[-1]
        assert messages[-1] == {"role": "user", "content": "帮我看看下载"}
        assert provider_config.agent is not None
        assert provider_config.agent.character_id == asst_session.character_id()

        store = asst_session.store(cfg)
        store.flush()
        assert len(store.list_meta(asst_session.character_id())) == 1
        assert store.list_meta("shenshen") == []
        from pathlib import Path

        assert not (Path(cfg.dir) / "sessions" / "shenshen").exists()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_streaming_delta_grows_the_bubble(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "写点东西")
        service.delta.emit(rid, "第一段")
        service.delta.emit(rid, "，第二段")
        app.processEvents()
        assert _text_of(panel) == "第一段，第二段"
        assert panel.state_text() == "正在处理…"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_reasoning_is_folded_with_neutral_titles(tmp_path):
    """助手这格的折叠标题是**中性**的「思考中… / 思考过程」，不带表情前缀。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "想一下")
        service.activity.emit(rid, "reasoning", "我先看看目录结构")
        bubble = _last_bubble(panel)
        assert _pump_until(lambda: THINKING_TITLE_TEXT in bubble.thinking.toggle.text())
        assert not bubble.thinking.toggle.isHidden()
        assert "我先看看目录结构" in bubble.thinking.body.text()
        toggle = bubble.thinking.toggle.text()
        assert "💭" not in toggle and "🛠" not in toggle and "🌐" not in toggle

        service.delta.emit(rid, "看完了")
        assert _pump_until(lambda: THINKING_DONE_TITLE_TEXT in bubble.thinking.toggle.text())
        assert "💭" not in bubble.thinking.toggle.text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_credential_in_reasoning_is_redacted_on_screen(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "用这个 key")
        secret = "sk-abcdefghijklmnopqrstuvwxyz012345"
        service.activity.emit(rid, "reasoning", f"用户的 key 是 {secret}")
        bubble = _last_bubble(panel)
        assert _pump_until(lambda: "已隐去" in bubble.thinking.body.text())
        assert secret not in bubble.thinking.body.text()
        assert secret not in bubble.thinking.record[0]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_tool_status_lines_are_visible(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "读一下文件")
        service.activity.emit(rid, "status", "正在读取 notes.txt")
        app.processEvents()
        assert "正在读取 notes.txt" in _last_bubble(panel).steps_text()
        assert not _last_bubble(panel).steps.isHidden()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_finished_persists_the_reply_and_leaves_a_done_state(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "帮我整理")
        service.delta.emit(rid, "整理好了")
        service.finished.emit(rid, "整理好了")
        app.processEvents()

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        assert session is not None
        assert [m.content for m in session.messages] == ["帮我整理", "整理好了"]
        assert panel.state_text() == "完成"
        assert panel.input_enabled()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_reasoning_is_persisted_with_the_reply(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "想一下再答")
        service.activity.emit(rid, "reasoning", "先列个计划")
        service.activity.emit(rid, "status", "正在读取 a.txt")
        service.finished.emit(rid, "答完了")
        app.processEvents()

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        reply = session.messages[-1]
        assert reply.role == "assistant"
        assert "先列个计划" in reply.reasoning
        assert any("正在读取 a.txt" in line for line in reply.activity)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_error_state_is_shown_plainly_without_joking(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        service.error.emit(rid, "网络连接失败：timed out")
        app.processEvents()
        state = panel.state_text()
        assert state == "上一轮失败 · 可重试", "底部只报短状态（复审 P0-2）"
        # 状态行只报短状态，完整原因在消息格正文/步骤与 tooltip 里，不在底部重复
        assert "timed out" in panel.state_label.toolTip()
        assert "timed out" in _last_bubble(panel).steps_text()
        for cute in ("呜呜", "嘤", "才不是", "嘻嘻"):
            assert cute not in state
        assert panel.input_enabled()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_stopped_state_is_shown(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        service.stopped.emit(rid)
        app.processEvents()
        assert "停下" in panel.state_text()
        assert panel.input_enabled()
        assert "未完成" in _last_bubble(panel).steps_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def _reopen(cfg):
    """关掉再开一个真面板（`store.latest` 会把上一轮的会话读回来）。"""
    asst_session.store(cfg).flush()
    reopened = asst_panel.AssistantPanel(cfg)
    app.processEvents()
    return reopened


def test_failed_turn_is_persisted_and_still_visible_after_reopening(tmp_path):
    """失败也落盘：重开会话不能只剩用户问题（而且不许读成"已完成"）。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑个长任务")
        service.delta.emit(rid, "我先读一下目录")
        service.error.emit(rid, "网络连接失败：timed out")
        app.processEvents()
        session_id = panel.session.session_id
    finally:
        panel.deleteLater()
        _pump_deferred()

    store = asst_session.store(cfg)
    store.flush()
    saved = store.load(session_id, asst_session.character_id())
    assert saved is not None
    assert [m.role for m in saved.messages] == ["user", "assistant"]
    failure = saved.messages[-1].content
    assert "我先读一下目录" in failure, "已经流出来的半截正文不该丢"
    assert "timed out" in failure, "失败原因必须原样落盘"
    assert "未完成" in failure and "失败" in failure

    reopened = _reopen(cfg)
    try:
        assert [bubble.role for bubble in reopened._bubbles] == ["user", "assistant"]
        shown = reopened._bubbles[-1]
        assert "timed out" in shown.text() and "未完成" in shown.text()
        assert shown.state() == asst_cards.STATE_FAILED, "重开后这一格仍是失败终态"
    finally:
        reopened.deleteLater()
        _pump_deferred()


def test_stopped_turn_is_persisted_and_still_visible_after_reopening(tmp_path):
    """用户停下也落盘：历史里看得见"这一轮没做完"，不伪装成一条完整回复。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件长事")
        service.delta.emit(rid, "第一步做完了")
        service.stopped.emit(rid)
        app.processEvents()
        session_id = panel.session.session_id
    finally:
        panel.deleteLater()
        _pump_deferred()

    store = asst_session.store(cfg)
    store.flush()
    saved = store.load(session_id, asst_session.character_id())
    assert [m.role for m in saved.messages] == ["user", "assistant"]
    stopped = saved.messages[-1].content
    assert "第一步做完了" in stopped
    assert "停下" in stopped and "未完成" in stopped
    assert stopped.strip() != "第一步做完了", "不能把半截正文当成完整回复落盘"

    reopened = _reopen(cfg)
    try:
        shown = reopened._bubbles[-1]
        assert "未完成" in shown.text()
        assert shown.state() == asst_cards.STATE_STOPPED
    finally:
        reopened.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 会话列表
def test_new_session_button_switches_to_a_fresh_session(tmp_path):
    panel, _, _ = _panel(tmp_path)
    try:
        first = panel.session.session_id
        panel.new_session()
        assert panel.session.session_id != first
        assert panel.session.character_id == asst_session.character_id()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_session_list_only_lists_the_assistant_namespace(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        role_store = asst_session.store(cfg)
        role_session = role_store.create("shenshen", "p", "角色人设")
        role_session.messages = [ChatMessage("user", "角色的对话")]
        role_store.save(role_session)
        role_store.flush()

        _send(panel, service, "助手的问题")
        service.finished.emit(service.sent[-1][2], "助手的回答")
        app.processEvents()
        panel.refresh_sessions()

        labels = [panel.session_list.item(i).text() for i in range(panel.session_list.count())]
        assert len(labels) == 1
        assert all("角色的对话" not in text for text in labels)
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 关闭收口
def test_close_while_busy_defers_destruction_until_the_worker_ends(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        _send(panel, service, "长任务")
        service.worker.running = True

        panel.close()
        _pump_deferred()
        assert shiboken6.isValid(panel), "在飞回合未退出就销毁会把 QThread 一起炸掉"

        service.worker.running = False
        service.worker.finished.emit()
        _pump_deferred()
        assert not shiboken6.isValid(panel), "回合结束后应完成销毁"
        assert service.detached is True
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_close_when_idle_destroys_immediately(tmp_path):
    panel, service, _ = _panel(tmp_path)
    panel.close()
    _pump_deferred()
    assert not shiboken6.isValid(panel)
    assert service.detached is True


# ------------------------------------------------------------------ PetInstance 入口
def _make_instance(tmp_path):
    from pet.app import PetInstance

    shell = types.SimpleNamespace(
        enable_chat=True,
        chat_build_capable=True,
        system_notify=lambda *a, **k: None,
        island=None,
        island_chat=None,
        _settings_child_active=False,
        _decode_hub=None,
        _refresh_tray_menu=lambda: None,
        instance=None,
    )
    inst = PetInstance(shell, Config(base=tmp_path))
    shell.instance = inst
    inst.win = _FakePet()
    inst.win.show()
    return inst


def test_pet_instance_opens_the_assistant_panel(tmp_path):
    inst = _make_instance(tmp_path)
    try:
        inst.open_assistant()
        panel = inst.assistant_panel
        assert panel is not None and shiboken6.isValid(panel)
        assert panel.objectName() == "assistant-window"
        assert panel.session.character_id == asst_session.character_id()
    finally:
        panel = getattr(inst, "assistant_panel", None)
        if panel is not None and shiboken6.isValid(panel):
            panel.close()
        _pump_deferred()


def test_opening_both_chat_and_assistant_keeps_sessions_and_memory_apart(tmp_path):
    inst = _make_instance(tmp_path)
    try:
        inst.open_modern_chat()
        inst.open_assistant()
        chat = inst.modern_chat_window
        assistant = inst.assistant_panel
        assert chat is not assistant
        assert chat.session.character_id == "shenshen"
        assert assistant.session.character_id == asst_session.character_id()
        assert chat.session.session_id != assistant.session.session_id
        assert assistant.store.root == chat.store.root  # 同一个 sessions 根，不同目录
        assert asst_session.memory_path_for(inst.config) == (
            inst.config.dir and __import__("pathlib").Path(inst.config.dir)
            / "sessions" / "assistant" / "memory.json")
    finally:
        for window in (inst.modern_chat_window, getattr(inst, "assistant_panel", None)):
            if window is not None and shiboken6.isValid(window):
                window.close()
        _pump_deferred()


def test_open_assistant_is_refused_without_the_chat_build(tmp_path, monkeypatch):
    """no-chat 变体里 `pet.chat` / `pet.assistant` 都不在包内：入口必须早退。"""
    from pet import module_manifest

    inst = _make_instance(tmp_path)
    try:
        monkeypatch.setattr(module_manifest, "module_present", lambda name: False)
        inst.open_assistant()
        assert getattr(inst, "assistant_panel", None) is None
    finally:
        _pump_deferred()


def test_external_config_apply_never_imports_the_assistant_in_a_no_chat_build(monkeypatch):
    """复审第二轮 P1-1：外部配置应用路径不许在 no-chat 产物里 import 助手包。

    三端构建脚本对 no-chat 变体一律 ``--exclude-module pet.chat`` **和**
    ``--exclude-module pet.assistant``。外部保存后 `_apply_external_config_change`
    会走一次「通知已存在的面板」，无条件 import 就是 ``ModuleNotFoundError``：
    用户改一个无关设置，整条运行期应用链断在这里。

    判据沿用仓库既有那一条（`pet/__main__._assistant_available` 也是它）：
    `module_manifest.module_present` 查表，不 import、不吞 ImportError。
    """
    import builtins

    from pet import module_manifest
    from pet.assistant import live_panels
    from pet.services.assistant_panels import notify_open_panels

    calls: list = []
    monkeypatch.setattr(live_panels, "publish_to_open_panels",
                        lambda instances=(): calls.append(tuple(instances)) or 1)
    monkeypatch.setattr(module_manifest, "module_present", lambda name: False)
    imported: list = []
    real_import = builtins.__import__

    def _spy(name, *args, **kwargs):
        imported.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _spy)

    assert notify_open_panels(()) == 0
    assert calls == [], "no-chat 产物里不许假装刷新过面板"
    assert [name for name in imported if name.startswith("pet.assistant")] == [], (
        f"no-chat 产物里 import 了助手包：{imported}")


def test_external_config_apply_refreshes_panels_when_the_assistant_is_built(monkeypatch):
    """正面：产物带助手时这条通知照旧扇出（门控不能把正常变体一起关掉）。"""
    from pet import module_manifest
    from pet.assistant import live_panels
    from pet.services.assistant_panels import notify_open_panels

    calls: list = []
    monkeypatch.setattr(live_panels, "publish_to_open_panels",
                        lambda instances=(): calls.append(tuple(instances)) or 1)
    monkeypatch.setattr(module_manifest, "module_present",
                        lambda name: name in {"pet.assistant", "pet.chat"})
    assert notify_open_panels(("inst",)) == 1
    assert calls == [("inst",)]


# ------------------------------------------------------------------ 抽屉（S5-2 / S6-6）
def test_settings_drawer_is_lazy_and_carries_the_permission_rows(tmp_path):
    """抽屉首次打开才建（构造期不付这份钱），建好后六项权限 + 人设都在。"""
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.drawer is None, "抽屉必须是懒建的（构造期 28 控件那一步不许变重）"
        panel.open_settings()
        assert panel.drawer_page() == "settings"
        assert panel.drawer is not None
        for key in ("chat_agent_tools", "chat_agent_tool_rounds", "chat_agent_fs_roots",
                    "chat_agent_write_enabled", "chat_agent_write_root", "chat_agent_exec",
                    "assistant_persona"):
            assert key in panel.settings_drawer.rows, key
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_settings_drawer_scrolls_instead_of_squeezing_its_rows(tmp_path):
    """真实窗口里设置抽屉必须能滚：九条长说明硬塞一屏会把行压扁、文字叠住。"""
    from PySide6.QtWidgets import QScrollArea

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(900, 640)
        panel.open_settings()
        app.processEvents()
        from PySide6.QtWidgets import QScrollArea as _QScrollArea

        scroll = panel.drawer.findChild(_QScrollArea, "assistant-drawer-scroll")
        assert scroll is not None, "设置抽屉必须包在滚动区里"
        assert scroll.widgetResizable()
        assert panel.drawer.width() >= 360
        assert scroll.verticalScrollBar().maximum() > 0, "640 高装不下九行时必须有滚动范围"
        tallest = max(row.minimumSizeHint().height() for row in panel.settings_drawer.rows.values())
        assert tallest > 20, "行被压到 20px 以下说明布局仍在硬挤"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_settings_drawer_toggles_closed_on_second_click(tmp_path):
    panel, _, _ = _panel(tmp_path)
    try:
        panel.open_settings()
        assert panel.drawer_page() == "settings"
        panel.open_settings()
        assert panel.drawer_page() == ""
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_task_log_drawer_switches_page_and_refreshes(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "干点活")
        service.finished.emit(rid, "干完了")
        app.processEvents()
        panel.open_task_log()
        assert panel.drawer_page() == "task_log"
        assert panel.task_log_drawer is not None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_failed_settings_save_note_survives_closing_and_reopening_the_drawer(tmp_path):
    """保存失败的「未保存」提示在收起→重开抽屉后仍在（终审第二次）。

    `open_settings()` 每次重开都会 `refresh()`；无条件 hide 会让提示在重开后消失，
    而内存 cfg 已被 `set()` 改过、磁盘一个字节都没写——用户看到的是"已经存好了"。
    """
    panel, _, cfg = _panel(tmp_path)
    try:
        panel.open_settings()
        drawer = panel.settings_drawer
        cfg.save = lambda: False
        drawer.rows["chat_agent_exec"].setChecked(True)
        assert drawer.save() is False
        assert not drawer.save_status.isHidden()

        panel.open_settings()                  # 再点一次 = 收起
        assert panel.drawer_page() == ""
        panel.open_settings()                  # 重开（面板在这里 refresh）
        assert panel.drawer_page() == "settings"
        assert not drawer.save_status.isHidden(), "重开抽屉后仍要看得见「未保存」"
        assert "未保存" in drawer.save_status.text()
        assert cfg.get("chat_agent_exec") is True, "草稿还在内存里（磁盘没写）"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_agent_timeline_entry_asks_for_strict_ownership(tmp_path):
    """助手备用的「任务记录」窗口必须走严格归属（匿名老行属于角色的历史）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        dialog = panel.open_agent_timeline()
        try:
            assert dialog.strict_ownership is True
            assert dialog.character_id == asst_session.character_id()
        finally:
            dialog.close()
            dialog.deleteLater()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_credential_shaped_failure_reason_is_gated_before_persisting(tmp_path):
    """失败原因先过凭据闸再落盘：正文与步骤行都不回显密钥，失败事实照旧。

    落盘的正文会进下一轮模型上下文，所以这里的原文不只是"屏幕上多一行"。
    """
    from pet.chat import agent_progress

    secret = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        service.error.emit(rid, f"401 Unauthorized：key {secret} 无效")
        app.processEvents()
        assert secret not in panel.state_text(), "屏幕上也不许回显密钥"
        assert panel.state_text() == "上一轮失败 · 可重试", "失败事实照旧显示"
        session_id = panel.session.session_id
    finally:
        panel.deleteLater()
        _pump_deferred()

    store = asst_session.store(cfg)
    store.flush()
    saved = store.load(session_id, asst_session.character_id())
    failed = saved.messages[-1]
    assert secret not in failed.content, "失败原因里的密钥不许随正文落盘（还会进下一轮上下文）"
    assert agent_progress.CREDENTIAL_ERROR_SUMMARY in failed.content, "命中凭据要给出安全摘要"
    assert "未完成" in failed.content and "失败" in failed.content, "文字结构不变"
    assert secret not in "\n".join(failed.activity), "步骤行也落盘（activity），同样过闸"


def test_saving_the_settings_drawer_refreshes_the_header(tmp_path):
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_enabled", False)
        panel.refresh_status()
        assert "只读" in panel.status_text()

        panel.open_settings()
        panel.settings_drawer.rows["chat_agent_write_enabled"].setChecked(True)
        assert panel.settings_drawer.save() is True
        assert "只读" not in panel.status_text()
        assert cfg.get("chat_agent_write_enabled") is True
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------- 4.5.0 UX 返工（视觉结构）
def test_empty_state_is_a_pet_forward_home(tmp_path):
    """空态是桌宠首页：88px 桌宠大图 + 标题 + 一行说明 + 三张横向意图卡。

    第三版（蓝白工作台）：不再有编号导语、kicker、弧线装饰；头像就是桌宠缩略图
    （取不到时是简洁占位圆，不是字印、不是鲸蛙图）。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.empty_state_visible()
        empty = panel.empty_state
        assert empty.avatar.width() == 88 and empty.avatar.height() == 88
        assert empty.avatar.objectName() == "assistant-pet-avatar"
        assert empty.title.text() == "今天想让我做什么？"
        assert empty.title.font().pixelSize() == 28
        assert empty.hint.text().strip(), "空态要有一行说明，不能只有标题"
        assert not hasattr(empty, "kicker"), "kicker 已删"
        assert panel.suggestion_texts() == ["整理下载文件夹", "读一份资料", "定个提醒"]
        for card in empty.cards:
            assert card.objectName() == "assistant-intent-card"
            assert card.isEnabled()
            assert card.title().strip() and card.detail().strip()
            assert card.icon_block.pixmap() is not None
            assert card.chevron is not None, "每张卡一枚细线箭头"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_suggestion_chip_fills_the_input_without_sending(tmp_path):
    """点意图卡只填入输入框（不自动发送）——发送与否是用户的决定。"""
    panel, service, _ = _panel(tmp_path)
    try:
        assert service.sent == []
        panel.empty_state.cards[0].click()
        app.processEvents()
        assert panel.input_text() == "整理下载文件夹"
        assert service.sent == [], "点建议不许替用户把消息发出去"
        assert panel.send_enabled(), "填进来之后发送键该是活的"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_intent_row_answers_a_real_mouse_click(tmp_path):
    """真实鼠标点在**文字上**也要落到那一行（子控件不接鼠标）。

    这一条防的是"点击热区只有行内空白"：标签如果吃了鼠标事件，用户点在标题上就
    什么都不会发生，而 `.click()` 用例是看不出来的。
    """
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtTest import QTest

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        row = panel.empty_state.cards[1]
        target = row.title_label.geometry().center()
        QTest.mouseClick(row, _Qt.MouseButton.LeftButton, pos=target)
        app.processEvents()
        assert panel.input_text() == "读一份资料"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_empty_state_yields_to_the_conversation_once_a_turn_starts(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "干点活")
        app.processEvents()
        assert not panel.empty_state_visible()
        service.finished.emit(rid, "干完了")
        app.processEvents()
        assert not panel.empty_state_visible()

        panel.new_session()
        app.processEvents()
        assert panel.empty_state_visible(), "新对话回到空态"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_user_and_assistant_bubbles_are_left_and_right_aligned(tmp_path):
    """用户右对齐、助手左对齐，宽度上限分别是 500 / 620。

    视觉第二版：用户是强调色块面（白字、无重边），助手**没有整块白卡**——左侧
    2px 发丝线 + 小字印「鱼」+ 正文的编辑式排版。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "帮我看看下载文件夹")
        service.finished.emit(rid, "看完了")
        app.processEvents()
        user, assistant = panel._bubbles[0], panel._bubbles[1]
        assert user.role == asst_cards.ROLE_USER and user.alignment() == "right"
        assert assistant.role == asst_cards.ROLE_ASSISTANT
        assert assistant.alignment() == "left"
        assert user.width_cap() == asst_cards.USER_MAX_WIDTH == 500
        assert assistant.width_cap() == asst_cards.ASSISTANT_MAX_WIDTH == 600
        # 实际能占多宽 = min(角色上限, 消息区可用宽度)，任何时刻都不许超过角色上限
        assert user.surface.maximumWidth() <= asst_cards.USER_MAX_WIDTH
        assert assistant.surface.maximumWidth() <= asst_cards.ASSISTANT_MAX_WIDTH
        # 助手那侧的身份是**桌宠缩略图头像**（28px），用户这侧没有头像
        assert assistant.avatar is not None
        assert assistant.avatar.objectName() == "assistant-pet-avatar"
        assert assistant.avatar.width() == 28
        assert assistant.role_label.text() == asst_cards.ROLE_LABEL
        assert user.avatar is None and user.role_label is None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_steps_are_a_lightweight_list_not_one_gray_block(tmp_path):
    """工具进度是「圆点 + 一行字」的步骤条，最多 8 行，失败行带语义标记。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "读一下")
        for index in range(12):
            service.activity.emit(rid, "status", f"第 {index} 步")
        app.processEvents()
        bubble = _last_bubble(panel)
        lines = bubble.steps.lines()
        assert len(lines) == asst_cards.MAX_STEP_LINES
        assert lines[-1] == "第 11 步" and lines[0] == "第 4 步"
        assert len(bubble.steps._rows) == asst_cards.MAX_STEP_LINES
        # 每条都是独立的一行控件（不是一整块文字）
        assert bubble.steps._rows[0].objectName() == "assistant-step-row"

        service.error.emit(rid, "403 拒绝：没有权限")
        app.processEvents()
        last = bubble.steps._rows[-1]
        assert last.property("kind") == asst_cards.STEP_FAILED
        assert "403 拒绝：没有权限" in bubble.steps_text(), "失败原因仍原样可读"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_header_and_rail_keep_their_names_for_visual_contract(tmp_path):
    """视觉契约的 objectName 与尺寸令牌（QSS 按这些名字走，测试也跟着钉住）。

    第三版布局令牌：浅色侧栏 220（`assistant-rail`）、56px 细头、无边框窗
    （940×680 / 最小 860×580）、36px 圆形发送键、400px 抽屉。
    """
    from PySide6.QtCore import Qt as _Qt

    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.objectName() == "assistant-window"
        assert panel.header.height() == 56
        assert panel.findChild(QWidget, "assistant-rail").width() == 220
        assert panel.windowFlags() & _Qt.WindowType.FramelessWindowHint
        assert panel.size().width() == 940 and panel.size().height() == 680
        assert panel.minimumSize().width() == 860 and panel.minimumSize().height() == 580
        assert panel.settings_button.objectName() == "assistant-open-settings"
        assert panel.task_log_button.objectName() == "assistant-open-tasklog"
        assert panel.new_session_button.objectName() == "assistant-new-session"
        assert panel.send_button.objectName() == "assistant-send"
        assert panel.send_button.size().width() == 36
        assert panel.send_button.text() == "", "发送键是矢量箭头，不是字符"
        assert not panel.send_button.icon().isNull()
        assert panel.input.placeholderText() == (
            "要肥鱼帮你做什么？Enter 发送 / Shift+Enter 换行")
        assert not hasattr(panel, "composer_tick"), "输入区不再有竖线标"
        assert panel.brand_mark.width() == 36 and panel.brand_mark.height() == 36
        assert panel.wordmark.text() == "肥鱼助手"
        assert panel.brand_subtitle.text() == "随时待命"
        assert not hasattr(panel, "kicker")
        # 品牌是**桌宠缩略图**（不再是字印）
        assert panel.brand_mark.objectName() == "assistant-pet-avatar"
        assert panel.brand_mark.width() == 36
        assert not hasattr(panel, "composer_tick"), "输入区不再有竖线标"
        # 底部导航项在侧轨里（不挤在顶栏）
        assert panel.settings_button.parent() is panel.rail
        assert panel.task_log_button.parent() is panel.rail
        # 抽屉是覆盖层：940 宽时 400，覆盖主区右侧，侧轨与主区几何都不变
        main_width = panel.main_frame.width()
        panel.open_settings()
        assert panel.drawer.width() == 400
        assert panel.rail_visible()
        assert panel.main_frame.width() == main_width
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_send_button_is_disabled_while_the_input_is_empty(tmp_path):
    """空输入时发送键禁用（按下去什么都不发生，那就不该看起来能按）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.send_enabled() is False
        panel.set_input_text("   ")
        app.processEvents()
        assert panel.send_enabled() is False, "全空白也算空输入"
        panel.set_input_text("做件事")
        app.processEvents()
        assert panel.send_enabled() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_busy_turn_shows_stop_and_disables_send(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        app.processEvents()
        assert not panel.stop_button.isHidden()
        assert panel.send_enabled() is False
        assert panel.input_enabled() is False
        service.stopped.emit(rid)
        app.processEvents()
        assert panel.stop_button.isHidden()
        assert panel.input_enabled() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_bubble_width_never_exceeds_the_available_width_or_the_role_cap(tmp_path):
    """气泡宽度三条边界：内容地板、角色上限、消息区可用宽度（取小者）。

    这条是真机截图的回归点：富文本自动换行的 QLabel 报的首选宽度很小，不做这三层
    夹的话气泡会被挤成一条窄柱；夹错了（忘了减头像位）则右边缘被裁掉。
    """
    from pet.assistant.cards import (
        ASSISTANT_MAX_WIDTH,
        BUBBLE_MIN_WIDTH,
        USER_MAX_WIDTH,
        AssistantBubble,
    )

    user = AssistantBubble(asst_cards.ROLE_USER, "一句话")
    assistant = AssistantBubble(asst_cards.ROLE_ASSISTANT, "一句话")

    user.apply_available_width(2000)
    assistant.apply_available_width(2000)
    assert user.surface.maximumWidth() == USER_MAX_WIDTH
    assert assistant.surface.maximumWidth() == ASSISTANT_MAX_WIDTH
    assert BUBBLE_MIN_WIDTH <= user.surface.minimumWidth() <= USER_MAX_WIDTH

    # 窄下来：上限跟着可用宽度走（这一版助手不再有头像列，不必再扣头像位）
    user.apply_available_width(300)
    assistant.apply_available_width(300)
    assert user.surface.maximumWidth() <= 300
    assert assistant.surface.maximumWidth() <= 300
    assert assistant.surface.minimumWidth() <= assistant.surface.maximumWidth()


# ------------------------------------------- 视觉第二版：无边框窗 / 侧轨让位 / 令牌
def test_window_drag_zones_are_the_rail_brand_and_the_header(tmp_path):
    """拖动区是侧轨品牌块与主区细头：按住左键交给窗口系统的原生移动。

    无边框窗没有系统标题栏，拖动只能自己接。这里钉的是**接线**（按下去会发起移动），
    真正的移动由 `QWindow.startSystemMove` 完成，不在测试里假装搬窗口。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtTest import QTest

    panel, _, _ = _panel(tmp_path)
    calls: list[int] = []
    panel._start_window_move = lambda: (calls.append(1), True)[1]
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        zones = panel.move_zones()
        assert panel.rail in zones and panel.header in zones

        QTest.mousePress(panel.header, _Qt.MouseButton.LeftButton, pos=QPoint(320, 32))
        app.processEvents()
        assert len(calls) == 1, "按住细头要发起窗口移动"

        QTest.mousePress(panel.rail, _Qt.MouseButton.LeftButton, pos=QPoint(120, 44))
        app.processEvents()
        assert len(calls) == 2, "侧轨品牌块也是拖动区"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_close_button_releases_the_window_through_close_event(tmp_path):
    """自绘的关闭按钮**不新开**收口路径：一样走 closeEvent → 释放窗口。"""
    panel, service, _ = _panel(tmp_path)
    panel.show()
    app.processEvents()
    try:
        panel.close_button.click()
        _pump_until(lambda: not shiboken6.isValid(panel) or not panel.isVisible(), 2.0)
        assert service.stopped_calls >= 1, "关窗要先停掉本轮"
        service.worker.running = False
        service.worker.finished.emit()
        _pump_deferred()
        assert not shiboken6.isValid(panel), "空闲关窗应当销毁"
        assert service.detached is True
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_drawer_keeps_the_rail_and_restores_after_closing(tmp_path):
    """抽屉打开时侧轨**不动**（覆盖层），收起后主区恢复原样。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.rail_visible()
        main_width = panel.main_frame.width()

        panel.open_settings()
        app.processEvents()
        assert panel.rail_visible(), "覆盖层方案下侧轨不许藏起来"
        assert panel.main_frame.width() == main_width, "主区也不许被压窄"
        assert panel.main_frame.width() >= 360

        panel.close_drawer()
        app.processEvents()
        assert panel.drawer_page() == ""
        assert panel.rail_visible()

        # 再点一次侧轨上的「设置」也能收起（同一条路径）
        panel.open_settings()
        assert panel.drawer_page() == "settings"
        panel.settings_button.click()
        app.processEvents()
        assert panel.drawer_page() == ""
        assert panel.rail_visible()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_drawer_close_button_is_reachable_while_the_overlay_is_open(tmp_path):
    """覆盖层打开时，「收起」按钮与遮罩是两条出口——都要在，而且点得动。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.open_task_log()
        app.processEvents()
        assert panel.rail_visible()
        assert panel.drawer_close.text() == "收起"
        panel.drawer_close.click()
        app.processEvents()
        assert panel.drawer_page() == ""
        assert panel.scrim.isHidden()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_stylesheet_tokens_are_all_substituted(tmp_path):
    """QSS 模板里不留占位符：所有 `__TOKEN__` 都被主题令牌替换掉。"""
    from pet.assistant import theme

    panel, _, cfg = _panel(tmp_path)
    try:
        sheet = panel.styleSheet()
        assert sheet, "样式表不该为空"
        for key in list(theme.TOKENS) + ["ACCENT", "ACCENT_SOFT", "ACCENT_DEEP"]:
            assert f"__{key}__" not in sheet, f"样式表里还有没替换的占位符 __{key}__"
        assert theme.PRIMARY in sheet and theme.PRIMARY_DEEP in sheet
        assert theme.CANVAS in sheet and theme.SURFACE in sheet and theme.FAIL in sheet
        # 两种蓝 + 一种红：上一版的海军蓝/暖纸/砖红都不许再出现
        for legacy in ("#132033", "#1e3557", "#f7f5ef", "#a33a2b", "#4d63c8"):
            assert legacy not in sheet.lower(), legacy
        assert theme.accent_for(cfg) == theme.PRIMARY
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_palette_is_two_blues_and_one_red(tmp_path):
    """只有两种蓝 + 一种红：主色/深主色/浅主蓝与一支低饱和红，没有第四支彩色。"""
    from pet.assistant import theme

    assert theme.PRIMARY == "#4F7BFF"
    assert theme.PRIMARY_DEEP == "#335FD6"
    assert theme.PRIMARY_SOFT == "#E8EFFF"
    assert theme.FAIL == "#D2554E"
    assert theme.CANVAS == "#F4F8FF" and theme.SURFACE == "#FFFFFF"
    # 没有衬线字体入口：整块面板都是系统黑体
    assert not hasattr(theme, "serif_font") and not hasattr(theme, "serif_family")


def test_status_dot_follows_the_turn_state(tmp_path):
    """状态小圆点跟着这轮走：处理中 → 失败 → 停下 → 完成回 idle。"""
    panel, service, _ = _panel(tmp_path)
    try:
        assert panel.status_dot.kind() == "idle"
        rid = _send(panel, service, "做件事")
        app.processEvents()
        assert panel.status_dot.kind() == "busy"
        service.error.emit(rid, "网络连接失败：timed out")
        app.processEvents()
        assert panel.status_dot.kind() == "failed"

        rid = _send(panel, service, "再来")
        service.stopped.emit(rid)
        app.processEvents()
        assert panel.status_dot.kind() == "stopped"

        rid = _send(panel, service, "第三件")
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert panel.status_dot.kind() == "idle"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_session_title_in_the_header_follows_the_conversation(tmp_path):
    """细头那一行是当前会话标题：新对话 → 首条用户消息 → 换会话跟着换。"""
    panel, service, _ = _panel(tmp_path)
    try:
        assert panel.title_label.text() == "工作台", "空态不重复写「新对话」"
        rid = _send(panel, service, "把下载里的截图归档")
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert panel.title_label.text() == "把下载里的截图归档"

        panel.new_session()
        app.processEvents()
        assert panel.title_label.text() == "工作台"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_intent_row_lights_its_accent_edge_on_hover(tmp_path):
    """悬停时意图行亮出左侧 accent 竖线（自持属性，可机器验，不只靠手感）。

    这一条防两件事：`QSS` 的 `:hover` 在这套透明/自绘表面上不一定生效（实测在本机
    Qt 6.11 上抓不到），以及"左边线画在了子控件上、鼠标一进标签就消失"。
    """
    from PySide6.QtCore import QEvent

    from pet.assistant import theme

    panel, _, cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        row = panel.empty_state.cards[1]
        origin = row.mapTo(panel, row.rect().topLeft())

        def edge() -> str:
            image = panel.grab().toImage()
            return image.pixelColor(
                origin.x() + 1, origin.y() + row.height() // 2).name()

        base = edge()
        app.sendEvent(row, QEvent(QEvent.Type.Enter))
        app.processEvents()
        assert row.is_hovered() is True
        assert row.property("hovered") is True
        hovered = edge()
        assert hovered != base, "悬停要能看出来（描边转主蓝 + 底色微蓝）"
        assert theme.contrast_ratio(hovered, theme.PRIMARY) < 1.35 or hovered.lower() != base.lower()

        app.sendEvent(row, QEvent(QEvent.Type.Leave))
        app.processEvents()
        assert row.is_hovered() is False
        assert edge() == base
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------- P0 复审：抽屉覆盖层 / 步骤 / 失败态
def test_drawer_is_an_overlay_and_never_squeezes_the_main_area(tmp_path):
    """抽屉是**覆盖层**：侧轨始终可见，主区不被压窄，抽屉压在右上。

    第一版是"收起侧轨、把抽屉挤进布局"，940 宽时主区只剩 320——复审 P0-1 要求
    改成覆盖：侧轨不动、主区宽度不变、抽屉浮在右侧。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        main_before = panel.main_frame.width()
        assert panel.rail_visible()

        panel.open_settings()
        app.processEvents()
        assert panel.rail_visible(), "抽屉打开时侧轨必须还在"
        assert panel.main_frame.width() == main_before, "抽屉不许压窄主区"
        assert panel.drawer.width() == 400
        # 抽屉是覆盖在主区之上的子控件（不在布局里），右侧留 DRAWER_INSET 的呼吸间隙
        assert panel.drawer.parent() is panel.main_frame
        inset = theme.DRAWER_INSET
        assert panel.drawer.x() + panel.drawer.width() == panel.main_frame.width() - inset
        # 遮罩盖住主区（点它关闭）
        assert panel.scrim.isVisible()
        assert panel.scrim.geometry() == panel.main_frame.rect()

        # 860 宽时抽屉仍覆盖，宽度在 360–380
        panel.resize(860, 580)
        app.processEvents()
        assert panel.rail_visible()
        assert 360 <= panel.drawer.width() <= 380, panel.drawer.width()
        assert panel.drawer.x() + panel.drawer.width() == panel.main_frame.width() - inset
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_drawer_closes_on_scrim_click_and_escape(tmp_path):
    """遮罩点击 / Esc 关闭抽屉；抽屉自己的关闭按钮是「收起」，不是第二个 ✕。"""
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtTest import QTest

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()

        panel.open_settings()
        app.processEvents()
        assert panel.drawer_page() == "settings"
        assert panel.drawer_close.text() == "收起"
        assert panel.drawer_close.icon().isNull(), "收起按钮不该是一枚 ✕ 图标"

        QTest.mouseClick(panel.scrim, _Qt.MouseButton.LeftButton)
        app.processEvents()
        assert panel.drawer_page() == ""

        panel.open_task_log()
        app.processEvents()
        assert panel.drawer_page() == "task_log"
        QTest.keyClick(panel, _Qt.Key.Key_Escape)
        app.processEvents()
        assert panel.drawer_page() == ""
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_steps_merge_one_row_per_step_and_collapse_after_the_turn(tmp_path):
    """步骤时间线：**一步只占一行**，状态原地推进，整轮结束后折叠（复审 P0-1）。

    播报层对同一个动作会先发"正在查看目录：x"再发"看完目录 x"；这两条必须合成一行，
    否则界面上同一步会并列两行（复审截图里 x≈310–480 那两行）。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "读一下下载目录")
        service.activity.emit(rid, "status", "📁 正在查看目录：下载")
        service.activity.emit(rid, "status", "📁 看完目录 下载（42 项）")
        app.processEvents()
        bubble = _last_bubble(panel)
        steps = bubble.steps.steps()
        assert len(steps) == 1, steps
        assert steps[0]["kind"] == asst_cards.STEP_OK
        assert "看完目录" in steps[0]["text"]
        assert len(bubble.steps._rows) == 1
        # 数据一条不丢：原文（含 glyph）留在 lines() 里给落盘与"复制详情"
        assert bubble.steps.lines() == ["📁 正在查看目录：下载", "📁 看完目录 下载（42 项）"]

        # 同一时刻最多一行进行中：新的"正在…"把旧的降级，不并列两条进行中
        service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：pytest -q")
        app.processEvents()
        kinds = [step["kind"] for step in bubble.steps.steps()]
        assert kinds.count(asst_cards.STEP_RUNNING) == 1
        assert bubble.steps.pulse_active(), "进行中要有脉冲（和未开始区分）"
        rows = bubble.steps._rows
        assert [row.property("kind") for row in rows][-1] == asst_cards.STEP_RUNNING

        service.finished.emit(rid, "看完了")
        app.processEvents()
        assert bubble.steps.collapsed(), "整轮结束后步骤要收起来"
        # 折叠成那一句「N 步 ›」（状态由卡头签说，摘要不再重复它）
        assert bubble.steps.summary_text() == "2 步 ›", bubble.steps.summary_text()
        assert not bubble.steps.pulse_active(), "折叠后不再脉冲"

        bubble.steps.toggle.click()
        app.processEvents()
        assert not bubble.steps.collapsed()
        assert len([r for r in bubble.steps._rows if not r.isHidden()]) == 2
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_failed_tool_result_replaces_its_running_row(tmp_path):
    """工具失败/被拦下也要**接管**自己那条"正在…"（P0-1 的失败分支）。

    成功结果沿用工具 glyph（按 glyph 配对），失败/被拦下换成 ❗/🚫（只能按动作名配对）；
    不配对的话，失败那一步会留下"正在跑…" + "没成功…"两行。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑一下测试")
        service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：pytest -q")
        app.processEvents()
        assert len(_last_bubble(panel).steps.steps()) == 1
        service.activity.emit(rid, "status", "❗ 跑一条命令没成功：exec_nonzero")
        app.processEvents()
        steps = _last_bubble(panel).steps.steps()
        assert len(steps) == 1, steps
        assert steps[0]["kind"] == asst_cards.STEP_FAILED
        assert "没成功" in steps[0]["text"]

        # 被拦下同理
        service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：rm -rf /")
        service.activity.emit(rid, "status", "🚫 跑一条命令被拦下：exec_denied_by_user")
        app.processEvents()
        steps = _last_bubble(panel).steps.steps()
        assert len(steps) == 2, steps
        assert steps[1]["kind"] == asst_cards.STEP_FAILED
        assert "被拦下" in steps[1]["text"]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_failed_turn_leads_with_a_conclusion_and_copies_details(tmp_path):
    """失败卡（复审 P0-2）：结论 + 未改动说明 + 折叠的技术详情 + 重试/复制两个按钮。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑一下测试")
        long_reason = ("provider 返回 429：当前额度不足（请求 id 2f7c9a…）；"
                       "已重试 2 次，最后一次在 12:41:07 放弃。")
        service.error.emit(rid, long_reason)
        app.processEvents()
        bubble = _last_bubble(panel)
        # 首行：一句人话结论
        assert bubble.conclusion() and "额度" in bubble.conclusion()
        assert "没有" not in bubble.conclusion(), "「没改动文件」是独立一行，不再塞进结论"
        # 第二行：未改动说明，正文色
        assert "文件没有被改动" in bubble.file_fact()
        assert bubble.file_fact_label.objectName() == "assistant-file-fact"
        assert not bubble.file_fact_label.isHidden()
        # 技术细节：默认折叠，点开才看得到，原文一字不改
        assert bubble.detail_text() == long_reason
        assert bubble.details_expanded() is False
        assert bubble.detail_label.isHidden()
        bubble.detail_toggle.click()
        app.processEvents()
        assert bubble.details_expanded() is True
        assert bubble.detail_label.text() == long_reason
        # 两个按钮：重试（主蓝）+ 复制详情（描边）
        assert not bubble.retry_button.isHidden()
        assert bubble.retry_button.property("variant") == "primary-small"
        assert not bubble.copy_button.isHidden()
        # 底部状态行是短句 + 可重试
        assert panel.state_text() == "上一轮失败 · 可重试"
        # 复制详情：结论 + 未改动说明 + 技术细节
        bubble.copy_button.click()
        app.processEvents()
        from PySide6.QtGui import QGuiApplication

        copied = QGuiApplication.clipboard().text()
        assert long_reason in copied and bubble.conclusion() in copied
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_retry_resends_the_same_user_message(tmp_path):
    """「重试」把上一条用户消息按同一条回合逻辑重发（不新增网络层、不改确认闸）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "把下载里的截图归档")
        service.error.emit(rid, "provider 返回 500")
        app.processEvents()
        assert len(service.sent) == 1
        bubble = _last_bubble(panel)
        assert not bubble.retry_button.isHidden()

        bubble.retry_button.click()
        app.processEvents()
        assert len(service.sent) == 2, "重试要真的再发一次"
        resent = repr(service.sent[-1][0])
        assert "把下载里的截图归档" in resent, "重发的仍是上一条用户消息"
        assert panel.input_text() == "", "重试不该往输入框里塞字"
        assert panel.state_text() == "正在处理…"

        # 忙的时候不许再发（避免两条回合交叉）
        assert panel.retry_last_turn() is False
        assert len(service.sent) == 2
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_empty_state_has_no_arc_or_watermark_decoration(tmp_path):
    """空态不留同心弧 / 淡水印 / 字印（第三版），也不再有 kicker 与编号。"""
    panel, _, _ = _panel(tmp_path)
    try:
        empty = panel.empty_state
        assert not hasattr(empty, "decoration")
        assert empty.findChild(QWidget, "assistant-empty-decoration") is None
        assert not hasattr(empty, "kicker")
        assert len(empty.cards) == 3
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_body_text_uses_600_px_cap_and_readable_secondary_ink(tmp_path):
    """正文上限 600；次级文字在暖纸上的对比度 ≥ 4.5:1，且没有小于 12px 的中文正文。"""
    from pet.assistant import theme

    assert asst_cards.ASSISTANT_MAX_WIDTH == 600
    assert theme.contrast_ratio(theme.INK_MUTED, theme.CANVAS) >= 4.5
    assert theme.contrast_ratio(theme.INK_MUTED, theme.SURFACE) >= 4.5
    assert theme.contrast_ratio(theme.INK, theme.CANVAS) >= 7.0
    # 用户气泡是深主色 + 白字（主色本身只有 3.7:1，不够正文）
    assert theme.contrast_ratio("#FFFFFF", theme.PRIMARY_DEEP) >= 4.5
    assert theme.BODY_PX >= 12 and theme.AUX_PX == theme.MIN_TEXT_PX == 12


# ------------------------------------------------- 第三版：桌宠缩略图 / 意图卡 / 页脚
class _FakePetWindow(QWidget):
    """桌宠宿主替身：只提供 `icon_pixmap(size)`（与真实 PetWindow 同名同义）。"""

    def __init__(self, pixmap=None) -> None:
        super().__init__()
        from PySide6.QtGui import QPixmap

        self._pixmap = pixmap if pixmap is not None else QPixmap()

    def icon_pixmap(self, size: int = 64):
        from PySide6.QtCore import Qt

        if self._pixmap.isNull():
            return self._pixmap
        return self._pixmap.scaled(
            size, size, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)


def _solid_pixmap(size: int = 64):
    from PySide6.QtGui import QColor, QPixmap

    pixmap = QPixmap(size, size)
    pixmap.fill(QColor("#4F7BFF"))
    return pixmap


def test_brand_avatars_reuse_the_application_icon(tmp_path):
    """品牌、空态、消息里三处头像都直接复用**桌宠软件图标**，与宿主帧无关。"""
    from pet.application_icon import load_application_icon

    assert not load_application_icon().isNull(), "测试环境应能读到 assets/icon.ico"
    cfg = Config(base=tmp_path)
    service = _FakeService()
    panel = asst_panel.AssistantPanel(cfg, service=service)
    try:
        assert not panel.windowIcon().isNull(), "窗口图标也要用软件图标"
        assert panel.brand_mark.has_pixmap(), "侧栏品牌要用软件图标"
        assert panel.empty_state.avatar.has_pixmap(), "空态大图要用软件图标"
        rid = _send(panel, service, "看看下载")
        service.finished.emit(rid, "看完了")
        app.processEvents()
        bubble = panel._bubbles[-1]
        assert bubble.avatar is not None and bubble.avatar.has_pixmap()
        for avatar in (panel.brand_mark, panel.empty_state.avatar, bubble.avatar):
            assert avatar.objectName() == "assistant-pet-avatar"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_icon_loading_failure_falls_back_to_a_placeholder(tmp_path, monkeypatch):
    """图标文件坏了也只是占位圆，面板不能因此变成故障点。"""
    from PySide6.QtGui import QIcon

    import pet.application_icon as application_icon
    from pet.assistant import chrome

    monkeypatch.setattr(application_icon, "load_application_icon", lambda: QIcon())
    chrome._ICON_CACHE.clear()
    try:
        panel, _, _ = _panel(tmp_path)
        try:
            assert panel.brand_mark.has_pixmap() is False
            assert panel.empty_state.avatar.has_pixmap() is False
            for widget in (panel.brand_mark, panel.empty_state.avatar):
                assert widget.objectName() == "assistant-pet-avatar"
                assert not widget.grab().isNull()
        finally:
            panel.deleteLater()
            _pump_deferred()
    finally:
        chrome._ICON_CACHE.clear()


def test_intent_cards_stack_when_the_column_is_narrow(tmp_path):
    """三张意图卡横向铺开，可用宽不够三张（<564）时改竖排，避免把主区挤成窄柱。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.empty_state.cards_stacked() is False
        # 两档窗口都够横排（主区 720 / 660），不必滚动
        panel.resize(860, 580)
        app.processEvents()
        assert panel.empty_state.cards_stacked() is False
        assert panel.size().height() == 580, "空态不许把窗口最小高度顶上去"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()

    # 更窄时（防御分支）改竖排：用一个独立的空态量它的阈值，避免被布局改回去
    from pet.assistant.cards import AssistantEmptyState

    from pet.assistant import cards as cards_mod

    # 阈值 = 三张卡的最小可读宽 + 两个间距（按**可用宽度**比，见 B8）
    assert cards_mod._CARDS_ROW_MIN_WIDTH == 3 * 180 + 2 * 12
    standalone = AssistantEmptyState()
    try:
        # 顶层窗口不能小于自身布局的最小宽度（674），所以这里直接驱动排版函数：
        # 几何那条路径由上面对 940/860 两档的真实窗口断言覆盖。
        standalone._relayout_cards(True)
        assert standalone.cards_stacked() is True
        standalone._relayout_cards(False)
        assert standalone.cards_stacked() is False
    finally:
        standalone.deleteLater()
        _pump_deferred()


def test_settings_actions_are_sticky_in_the_drawer_footer(tmp_path):
    """保存/撤销粘在抽屉底部：不在滚动内容里，且只在设置页出现。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.open_settings()
        app.processEvents()
        drawer = panel.settings_drawer
        assert drawer.actions_bar is not None
        assert drawer.actions_bar.parent() is panel.drawer_footer
        assert not panel.drawer_footer.isHidden()
        from PySide6.QtWidgets import QScrollArea as _QScrollArea

        scroll = panel.drawer.findChild(_QScrollArea, "assistant-drawer-scroll")
        assert scroll is not None
        assert scroll.widget().isAncestorOf(drawer.actions_bar) is False

        panel.open_task_log()
        app.processEvents()
        assert panel.drawer_footer.isHidden(), "任务记录页不放操作条"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_assistant_body_is_system_sans_only(tmp_path):
    """整块面板没有中文衬线：标题、正文、卡片标题都用系统黑体。"""
    from pet.assistant import theme

    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.empty_state.title.font().family() == theme.sans_family()
        assert panel.empty_state.title.font().pixelSize() == theme.H1_PX
        # 整张样式表里没有任何中文衬线声明（等宽只用于执行卡正文）
        sheet = panel.styleSheet()
        for serif_hint in ("Noto Serif", "Source Han Serif", "STSong", "SimSun", "宋体"):
            assert serif_hint not in sheet, serif_hint
        # 细头标题字号写在 QSS 里（15px）
        assert "QLabel#assistant-title" in sheet and "font-size: 15px" in sheet
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------- 第四轮复审：代码块 / 卡片宽度 / 焦点
CODE_REPLY = """归档完了，规则如下：

```python
RULE = {"截图": (".png", ".jpg"), "安装包": (".exe", ".msi")}
for name, exts in RULE.items():
    move(name, exts)   # 目标目录不存在时自动创建
```

上面就是全部规则，行内示例 `图片/截图/2026-10` 保持原样。"""


def test_fenced_code_renders_as_one_block_not_per_line_strips(tmp_path):
    """围栏代码块渲染成**一整块**（底色/描边在块上），行内代码仍是单个片段（P0-3）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "讲一下规则")
        service.delta.emit(rid, CODE_REPLY)
        service.finished.emit(rid, CODE_REPLY)
        app.processEvents()
        bubble = _last_bubble(panel)
        blocks = bubble.code_blocks()
        assert len(blocks) == 1, blocks
        block = blocks[0]
        assert block.objectName() == "assistant-code-block"
        assert "RULE = " in block.code() and "move(name, exts)" in block.code()
        assert "```" not in block.code(), "围栏标记不该进代码块内容"
        # 代码块是独立控件：正文的 QLabel 里不再有这段代码（不会被逐行拆成灰条）
        assert "RULE = " not in bubble.body.text()
        # 行内代码仍在文本段里，且是单个片段（不需要横跨多段底色）
        text_html = "".join(
            widget.text() for widget in bubble._body_widgets
            if widget is not bubble.body and hasattr(widget, "text"))
        assert "图片/截图/2026-10" in (bubble.body.text() + text_html)
        # 代码块高度受行数上限约束（超出块内滚动，气泡不跟着长）
        assert block.height() <= theme.CODE_PAD_Y * 2 + 40 * 16
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_code_block_keeps_long_lines_inside_the_bubble(tmp_path):
    """超宽代码行不许把气泡撑破：块内横向滚动，气泡宽度仍受角色上限约束。"""
    panel, service, _ = _panel(tmp_path)
    try:
        long_line = "console.log('" + "x" * 300 + "')"
        reply = "示例：\n\n```js\n" + long_line + "\n```\n"
        rid = _send(panel, service, "给我一段长代码")
        service.delta.emit(rid, reply)
        service.finished.emit(rid, reply)
        app.processEvents()
        bubble = _last_bubble(panel)
        block = bubble.code_blocks()[0]
        assert block.view.lineWrapMode() == type(block.view).LineWrapMode.NoWrap
        assert bubble.surface.maximumWidth() <= asst_cards.ASSISTANT_MAX_WIDTH
        assert block.width() <= bubble.surface.width()
    finally:
        panel.deleteLater()
        _pump_deferred()


# --------------------------------------- 第五轮复审：流式正文的段落配对（代码块开头）
def _stream_code(panel, service, chunks):
    """按 delta 逐段灌进最后一个气泡（真实流式路径），返回该气泡与 request id。"""
    rid = _send(panel, service, "给我一段代码")
    for chunk in chunks:
        service.delta.emit(rid, chunk)
        app.processEvents()
    return _last_bubble(panel), rid


def _assert_body_segments_aligned(bubble):
    """`_body_widgets` 必须与 `segments` 一一对应：代码段落在 CodeBlock，文本段落在 QLabel。

    隐藏的第一段占位（`bubble.body`）不进这条配对列表——它没有对应的 segment。
    """
    segments = bubble._segments()
    widgets = bubble._body_widgets
    assert len(widgets) == len(segments), (
        [type(widget).__name__ for widget in widgets], segments)
    for widget, (kind, body) in zip(widgets, segments):
        if kind == "code":
            assert isinstance(widget, asst_cards.CodeBlock), (
                type(widget).__name__, segments)
            assert widget.code() == body.rstrip("\n"), (widget.code(), body)
        else:
            assert not isinstance(widget, asst_cards.CodeBlock), (
                type(widget).__name__, segments)
            assert widget.text(), segments
    # `bubble.body` 只有在充当**第一段文本**时才算配上了对；没有文本段时它只是隐藏占位，
    # 必须留在配对表之外（否则整条正文会错位一格）。
    if bubble.body in widgets:
        assert segments[widgets.index(bubble.body)][0] == "text", (
            "隐藏占位控件没有对应 segment，不许进配对表", segments)
        assert not bubble.body.isHidden()
    else:
        assert bubble.body.isHidden()
        assert bubble.body.text() == "", bubble.body.text()


def test_streaming_code_only_reply_keeps_the_visible_code_block_in_sync(tmp_path):
    """以围栏开头、没有解释文字的流式回答：可见代码块必须跟着增量更新（不许停在第一段）。

    复审复现：纯代码段之前会插一个隐藏的 `self.body` 占位，占位进了 `_body_widgets`
    却没进 `_segment_kinds`，下一次同结构增量按位置配对时整体错位一格——代码写进隐藏
    QLabel，真正可见的 CodeBlock 保留旧内容。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        bubble, rid = _stream_code(
            panel, service, ["```python\n", "RULE = 1\n", "RULE = 2\n"])
        blocks = bubble.code_blocks()
        assert len(blocks) == 1, [type(widget).__name__ for widget in blocks]
        assert blocks[0].code() == "RULE = 1\nRULE = 2", blocks[0].code()
        assert "RULE" not in bubble.body.text(), "代码不许被写进隐藏占位 label"
        assert bubble.body.isHidden()
        _assert_body_segments_aligned(bubble)

        # 收尾：闭合围栏再补一句结语，配对仍要一一对应
        for chunk in ("```\n", "上面就是全部规则\n"):
            service.delta.emit(rid, chunk)
            app.processEvents()
        bubble = _last_bubble(panel)
        blocks = bubble.code_blocks()
        assert len(blocks) == 1 and blocks[0].code() == "RULE = 1\nRULE = 2"
        assert "上面就是全部规则" in bubble.body.text()
        _assert_body_segments_aligned(bubble)

        service.finished.emit(rid, bubble.text())
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.code_blocks()[0].code() == "RULE = 1\nRULE = 2"
        _assert_body_segments_aligned(bubble)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_streaming_consecutive_code_blocks_keep_their_own_content(tmp_path):
    """连续两个围栏块（中间没有文字）不许串味：第一块不许被第二块的内容覆盖。"""
    panel, service, _ = _panel(tmp_path)
    try:
        bubble, _rid = _stream_code(panel, service, [
            "```\na = 1\n", "```\n", "```\nb = 2\n", "b = 3\n"])
        blocks = bubble.code_blocks()
        assert len(blocks) == 2, [widget.code() for widget in blocks]
        assert blocks[0].code() == "a = 1", blocks[0].code()
        assert blocks[1].code() == "b = 2\nb = 3", blocks[1].code()
        _assert_body_segments_aligned(bubble)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_streaming_code_first_then_plain_text_keeps_segments_aligned(tmp_path):
    """代码块在前、闭合后被后续纯文本隔开：每一步的配对与内容都要对。"""
    panel, service, _ = _panel(tmp_path)
    try:
        bubble, rid = _stream_code(panel, service, ["```\nX = 1\n"])
        assert bubble.code_blocks()[0].code() == "X = 1"
        _assert_body_segments_aligned(bubble)

        service.delta.emit(rid, "X = 2\n")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.code_blocks()[0].code() == "X = 1\nX = 2", (
            bubble.code_blocks()[0].code())
        _assert_body_segments_aligned(bubble)

        service.delta.emit(rid, "```\n说明文字\n")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.code_blocks()[0].code() == "X = 1\nX = 2"
        assert "说明文字" in bubble.body.text()
        _assert_body_segments_aligned(bubble)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_streaming_plain_text_then_code_grows_both_segments(tmp_path):
    """文本在前、代码在后：文本段按段落变长、代码段按行变长时两边都不许错位。"""
    panel, service, _ = _panel(tmp_path)
    try:
        bubble, rid = _stream_code(panel, service, ["第一段\n"])
        assert "第一段" in bubble.body.text()
        _assert_body_segments_aligned(bubble)

        # 段落数变化（同一文本段里多出空行与下一段）
        service.delta.emit(rid, "\n第二段\n")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert "第二段" in bubble.body.text()
        _assert_body_segments_aligned(bubble)

        service.delta.emit(rid, "```py\nprint(1)\n")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.code_blocks()[0].code() == "print(1)"
        _assert_body_segments_aligned(bubble)

        service.delta.emit(rid, "print(2)\n")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.code_blocks()[0].code() == "print(1)\nprint(2)"
        assert "第二段" in bubble.body.text()
        _assert_body_segments_aligned(bubble)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_streaming_unclosed_fence_then_close_keeps_segments_aligned(tmp_path):
    """未闭合围栏先按代码段显示、闭合后结构再变一次：这条结构切换不许留下错位。"""
    panel, service, _ = _panel(tmp_path)
    try:
        bubble, rid = _stream_code(panel, service, ["```py\n", "code1\n", "code2\n"])
        assert bubble.code_blocks()[0].code() == "code1\ncode2"
        _assert_body_segments_aligned(bubble)

        service.delta.emit(rid, "```\n")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.code_blocks()[0].code() == "code1\ncode2"
        _assert_body_segments_aligned(bubble)

        service.delta.emit(rid, "小结如下\n\n第二段\n")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.code_blocks()[0].code() == "code1\ncode2"
        assert "小结如下" in bubble.body.text() and "第二段" in bubble.body.text()
        _assert_body_segments_aligned(bubble)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_intent_card_titles_are_not_eaten_by_the_arrow_at_860(tmp_path):
    """860 档首张意图卡标题不被箭头吃掉（P0-4）：标题可用宽度足够，或按需省略成 "…"。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        app.processEvents()
        card = panel.empty_state.cards[0]
        full = card.title()
        assert full == "整理下载文件夹"
        available = card.title_available_width()
        needed = card.title_label.fontMetrics().horizontalAdvance(full)
        assert available >= needed, (available, needed)
        assert card.title_label.text() == full, card.title_label.text()
        assert card.title_label.width() >= needed or card.title_label.text().endswith("…")
        # 三张卡都完整
        for other in panel.empty_state.cards:
            assert other.title_label.text() == other.title()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_composer_focus_is_visible_and_cards_have_their_own_focus_ring(tmp_path):
    """输入框聚焦有 2px 主蓝描边；卡片键盘焦点是 2px 描边（与 1px 的 hover 区分）。"""
    from PySide6.QtCore import QEvent

    from pet.assistant import theme

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.composer.property("focused") is False
        app.sendEvent(panel.input, QEvent(QEvent.Type.FocusIn))
        app.processEvents()
        assert panel.composer_focused() is True
        assert panel.composer.property("focused") is True
        app.sendEvent(panel.input, QEvent(QEvent.Type.FocusOut))
        app.processEvents()
        assert panel.composer_focused() is False

        sheet = panel.styleSheet()
        assert 'QFrame#assistant-composer[focused="true"]' in sheet
        assert "border: 2px solid " + theme.PRIMARY in sheet
        # 卡片的焦点态是 2px；hover 是 1px（两者不混）
        assert "QPushButton#assistant-intent-card:focus" in sheet
        focus_rule = sheet.split("QPushButton#assistant-intent-card:focus", 1)[1][:120]
        assert "2px solid" in focus_rule
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_rounds_are_a_segmented_picker_that_still_saves_the_number(tmp_path):
    """工具轮数改成分段选择（P1）：值仍是轮数本身，落盘键与默认值不变。"""
    panel, _, cfg = _panel(tmp_path)
    try:
        panel.open_settings()
        app.processEvents()
        picker = panel.settings_drawer.rows["chat_agent_tool_rounds"]
        assert picker.objectName() == "assistantChatAgentRounds"
        assert sorted(picker.buttons()) == [3, 5, 8, 12]
        assert picker.value() == 5, "默认值仍是 5"

        picker.buttons()[8].click()
        app.processEvents()
        assert picker.value() == 8
        assert panel.settings_drawer.save() is True
        assert cfg.get("chat_agent_tool_rounds") == 8, "落盘是数字，不是索引"
        assert isinstance(cfg.get("chat_agent_tool_rounds"), int)

        reloaded = Config(base=tmp_path)
        reloaded.reload()
        assert reloaded.get("chat_agent_tool_rounds") == 8
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_running_turn_swaps_the_send_button_for_a_stop_button(tmp_path):
    """运行态：发送键原位换成红色描边的圆形停止键（P1）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        app.processEvents()
        assert panel.send_button.isHidden(), "运行态不再摆着发送键"
        assert not panel.stop_button.isHidden()
        assert panel.stop_button.size().width() == 36
        assert "assistant-stop" == panel.stop_button.objectName()
        service.stopped.emit(rid)
        app.processEvents()
        assert panel.stop_button.isHidden()
        assert not panel.send_button.isHidden()
    finally:
        panel.deleteLater()
        _pump_deferred()


# --------------------------------------------- 第五轮：圆角 / 描边 / 浮层规范
def test_fillet_and_border_scale_is_one_source_of_truth(tmp_path):
    """圆角与描边只有一份刻度（卡片 12 / 抽屉 16 / 对话框 14 / 字段 8；描边只用一族）。"""
    from pet.assistant import theme

    assert (theme.RADIUS_CARD, theme.RADIUS_DRAWER,
            theme.RADIUS_DIALOG, theme.RADIUS_FIELD) == (12, 16, 14, 8)
    assert theme.BORDER == "#DDE4F0"
    assert theme.BORDER_SOFT == "#EBF0F8" and theme.BORDER_STRONG == "#C9D5E9"
    # 旧名字统一到同一族（不允许再出现第二种蓝边）
    assert theme.CARD_BORDER == theme.BORDER
    assert theme.CODE_BORDER == theme.BORDER
    assert theme.LINE == theme.BORDER_SOFT

    panel, _, _ = _panel(tmp_path)
    try:
        sheet = panel.styleSheet()
        # 抽屉是浮起来的白卡：四角圆角 + 一档描边（不再只有左边一条硬线）
        assert "border-radius: %dpx" % theme.RADIUS_DRAWER in sheet
        drawer_rule = sheet.split("QFrame#assistant-drawer {", 1)[1][:160]
        assert "background: %s" % theme.SURFACE in drawer_rule
        assert "border: 1px solid %s" % theme.BORDER in drawer_rule
        assert "border-left:" not in drawer_rule
        # 抽屉内部的分组瓦片不再套第二层描边
        card_rule = sheet.split("QFrame#assistant-settings-card {", 1)[1][:120]
        assert "border: none" in card_rule
        row_rule = sheet.split("QFrame#assistantTaskLogRow {", 1)[1][:120]
        assert "border: none" in row_rule
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_drawer_floats_with_breathing_room_on_all_four_sides(tmp_path):
    """抽屉四边都留 10px（右侧也不贴窗口边），不是一堵贴边的白墙。"""
    from pet.assistant import theme

    panel, _, _ = _panel(tmp_path)
    try:
        for width, height in ((940, 680), (860, 580)):
            panel.resize(width, height)
            panel.show()
            panel.open_settings()
            app.processEvents()
            inset = theme.DRAWER_INSET
            assert inset >= 8
            drawer = panel.drawer
            frame = panel.main_frame
            assert drawer.x() >= inset, drawer.geometry()
            assert drawer.geometry().right() <= frame.width() - inset
            assert drawer.y() >= inset
            assert drawer.geometry().bottom() <= frame.height() - inset
            # 主区没有被抽屉挤窄（覆盖层语义不变）：主区宽度 = 窗口去掉外框的透明
            # 边距与 1px 描边之后，再减掉侧轨。
            assert frame.width() == (
                panel.width() - theme.SHELL_MARGIN * 2 - theme.WINDOW_FRAME * 2
                - panel.rail.width())
            panel.close_drawer()
            app.processEvents()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ P0-4：停止要停住执行
# 复审阻断项：`stop_message()` 以前只调 `service.stop()`——那停的是模型流；`exec_shell`
# 正同步阻塞在协调器里，命令照跑。契约三条：按**本回合 + 本来源**精确取消在飞执行、
# 作废该回合（挡住"停止与 submit 交错"的新提交）、终态回来之前只说「正在停止」。

WAIT = 60.0  # 宽预算：真进程 + fsync 在慢 runner 上都不该挤爆它

_needs_windows = pytest.mark.skipif(not job.IS_WINDOWS, reason="执行器依赖 Windows Job Object")


def _exec_dirs(tmp_path):
    config_dir = tmp_path / "exec-cfg"
    config_dir.mkdir()
    workspace = tmp_path / "exec-ws"
    workspace.mkdir()
    return config_dir, workspace


def _wait_until(predicate, budget: float = WAIT) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _submit_async(coordinator, *, turn_uid, origin=coordinator_module.ORIGIN_USER):
    return run_in_thread(lambda: coordinator.submit(
        submission({"argv": (PYTHON, "-c", SLOW), "timeout_s": 30},
                   turn_uid=turn_uid, origin=origin)))


def _approve_when_asked(broker) -> str:
    broker.wait_until_asked(after=broker.ask_count)
    presentation = broker.presentations()[-1]
    assert broker.answer(presentation.request_id, confirm_module.DECISION_ALLOW)
    return presentation.request_id


def _coordinator_with_running_request(tmp_path, *, argv, turn_uid,
                                     origin=coordinator_module.ORIGIN_USER):
    """真协调器 + 真进程：请求进入 `running` 才返回（之后由测试决定怎么收尾）。"""
    config_dir, workspace = _exec_dirs(tmp_path)
    broker = confirm_module.ManualConfirmBroker()
    coordinator = make_coordinator(
        config_dir=str(config_dir), workspace_root=str(workspace), broker=broker)
    coordinator.request_turn_supersede(turn_uid)
    thread, box = run_in_thread(lambda: coordinator.submit(
        submission({"argv": argv, "timeout_s": 30}, turn_uid=turn_uid, origin=origin)))
    _approve_when_asked(broker)
    request_id = coordinator.in_flight()[0][0]
    assert _wait_until(lambda: coordinator.state_of(request_id) == coordinator_module.RUNNING), (
        "配方没有真的跑起来（后面的取消就没有意义）")
    return coordinator, thread, box, request_id


def _coordinator_with_slow_request(tmp_path, *, turn_uid, origin=coordinator_module.ORIGIN_USER):
    return _coordinator_with_running_request(
        tmp_path, argv=(PYTHON, "-c", SLOW), turn_uid=turn_uid, origin=origin)


@_needs_windows
def test_p0_4_stopping_cancels_the_running_execution(tmp_path):
    """点停止 → 在跑的配方被真的取消（终态 cancelled、耗时远小于 30 秒睡眠）。"""
    coordinator, thread, box, request_id = _coordinator_with_slow_request(
        tmp_path, turn_uid="t-stop")
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel._active_runtime = types.SimpleNamespace(
            exec_coordinator=coordinator, turn_uid="t-stop")
        panel._active_request_id = "rid-stop"
        panel._set_busy(True)  # 只有忙的时候才允许停
        started = time.monotonic()
        panel.stop_button.click()
        assert "正在停止" in panel.state_text(), (
            f"终态回来之前不许说已经停住：{panel.state_text()}")
        thread.join(WAIT)
        elapsed = time.monotonic() - started
    finally:
        panel.deleteLater()
        _pump_deferred()

    assert not thread.is_alive()
    result = box["result"]
    assert (result.status, result.code) == ("cancelled", "cancelled_running"), result
    assert elapsed < 20, f"命令没有被真的停住（耗时 {elapsed:.1f}s，慢配方要睡 30s）"
    assert coordinator.state_of(request_id) is None, "请求应当已经收尾"
    assert service.stopped_calls == 1, "模型流那一路照旧要停"


@_needs_windows
def test_p0_4_stopping_does_not_touch_another_origin(tmp_path):
    """只取消本回合本来源：调度器（或别的窗口）正在跑的任务必须原样跑完。"""
    coordinator, thread, box, request_id = _coordinator_with_running_request(
        tmp_path, argv=(PYTHON, "-c", "import time; time.sleep(1.5)"),
        turn_uid="occ-scheduler", origin=coordinator_module.ORIGIN_SCHEDULER)
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel._active_runtime = types.SimpleNamespace(
            exec_coordinator=coordinator, turn_uid="t-user")  # 本窗口这一回合没有在飞请求
        panel._active_request_id = "rid-other"
        panel._set_busy(True)
        panel.stop_button.click()
        thread.join(WAIT)
    finally:
        panel.deleteLater()
        _pump_deferred()

    result = box["result"]
    assert (result.status, result.code) == ("completed", "ok"), (
        f"助手停止把调度器那一路的任务取消了：{result.status}/{result.code}")
    assert coordinator.state_of(request_id) is None


@_needs_windows
def test_p0_4_stop_also_revokes_the_turn_so_late_submits_are_refused(tmp_path):
    """停止与 submit 交错：本回合作废，迟到的执行提交不许再排队。"""
    coordinator, thread, box, _request_id = _coordinator_with_slow_request(
        tmp_path, turn_uid="t-late")
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel._active_runtime = types.SimpleNamespace(
            exec_coordinator=coordinator, turn_uid="t-late")
        panel._set_busy(True)
        panel.stop_button.click()
        late = coordinator.submit(submission(
            {"argv": (PYTHON, "-c", "pass")}, turn_uid="t-late"))
        assert (late.status, late.code) == ("denied", "turn_superseded"), late
    finally:
        panel.deleteLater()
        _pump_deferred()
        thread.join(WAIT)
    assert box["result"].status == "cancelled"


# ------------------------------------------------------------------ P0-B：停止是原子的
# 复审二轮阻断：停止以前是「先枚举在飞请求 → 再发布回合失效」两步。
#   ① 两步之间进入 `_live` 的请求既不在枚举结果里，又受 T20「运行中不终止」保护 → 它照跑；
#   ② 第二步发布的是「切换 user 来源的**当前**回合」，会把另一个窗口的当前回合一起作废、
#      连它的待确认框一起关掉。
# 契约：一个原子入口（同一把锁内先永久拒该回合的新提交、再登记取消意图），目标只有
# 本窗口自己的 `(origin=user, turn_uid)`。


@_needs_windows
def test_p0_b_a_request_that_slips_into_running_during_the_stop_is_still_stopped(tmp_path):
    """停止过程中才进入运行的请求也必须被停住。

    旧的两步式停止在这里必漏：枚举时它还没登记（正卡在 `build`），等它进了 running，
    T20 又不许终止运行中的任务。用例在「枚举」那一刻放行并把它推到 running，把那段窗口
    显式构造出来；断言只看结论——停止之后这条执行不许继续跑。
    """
    config_dir, workspace = _exec_dirs(tmp_path)
    broker = confirm_module.ManualConfirmBroker()
    port = GatedPort(config_dir=str(config_dir), workspace_root=str(workspace))
    port.build_gate = threading.Event()
    coordinator = make_coordinator(
        config_dir=str(config_dir), workspace_root=str(workspace), broker=broker, port=port)
    coordinator.request_turn_supersede("t-race")

    slipped: list[bool] = []

    def _slip_into_running() -> bool:
        port.build_gate.set()
        broker.wait_until_asked(after=0)
        broker.answer(broker.presentations()[-1].request_id, confirm_module.DECISION_ALLOW)
        return _wait_until(
            lambda: coordinator_module.RUNNING in {state for _rid, state in coordinator.in_flight()},
            budget=20.0)

    original = coordinator.in_flight_of_origin

    def enumerate_then_slip(origin):
        snapshot = original(origin)
        # 旧实现的窗口：快照已经取走，请求随后才进入 running。
        slipped.append(_slip_into_running())
        return snapshot

    coordinator.in_flight_of_origin = enumerate_then_slip  # type: ignore[method-assign]

    thread, box = run_in_thread(lambda: coordinator.submit(submission(
        {"argv": (PYTHON, "-c", "import time; time.sleep(4)"), "timeout_s": 30},
        turn_uid="t-race")))
    panel, _service, _cfg = _panel(tmp_path)
    try:
        assert port.build_entered.wait(WAIT), "提交没有走到 build（用例没构造出窗口）"
        panel._active_runtime = types.SimpleNamespace(
            exec_coordinator=coordinator, turn_uid="t-race")
        panel._active_request_id = "rid-race"
        panel._set_busy(True)
        panel.stop_button.click()
        port.build_gate.set()  # 原子入口没有枚举这一步：这里补上放行
        thread.join(WAIT)
    finally:
        panel.deleteLater()
        _pump_deferred()

    result = box["result"]
    assert result.status != "completed", (
        f"停止之后这条执行还在跑（两步之间的窗口漏掉了它）：{result.status}/{result.code}"
        f"（枚举时放行过：{slipped}）")
    assert (result.status, result.code) in {
        ("cancelled", "cancelled_before_start"),
        ("cancelled", "cancelled_running"),
        ("denied", "turn_superseded"),
    }, result


@_needs_windows
def test_p0_b_stopping_one_window_spares_another_windows_running_turn(tmp_path):
    """A 窗口点停止：B 窗口的当前回合不许被换掉，它的任务必须原样跑完。"""
    config_dir, workspace = _exec_dirs(tmp_path)
    broker = confirm_module.ManualConfirmBroker()
    coordinator = make_coordinator(
        config_dir=str(config_dir), workspace_root=str(workspace), broker=broker)
    coordinator.request_turn_supersede("t-b")
    thread, box = run_in_thread(lambda: coordinator.submit(submission(
        {"argv": (PYTHON, "-c", "import time; time.sleep(1.5)"), "timeout_s": 30},
        turn_uid="t-b")))
    request_id = _approve_when_asked(broker)
    assert _wait_until(lambda: coordinator.state_of(request_id) == coordinator_module.RUNNING)

    panel, service, _cfg = _panel(tmp_path)
    try:
        panel._active_runtime = types.SimpleNamespace(
            exec_coordinator=coordinator, turn_uid="t-a")  # A 窗口自己的回合，没有在飞请求
        panel._active_request_id = "rid-a"
        panel._set_busy(True)
        panel.stop_button.click()
        assert coordinator.turn_uid == "t-b", (
            f"停止把另一个窗口的当前回合换掉了：{coordinator.turn_uid}")
        assert coordinator.state_of(request_id) == coordinator_module.RUNNING, (
            "停止把另一个窗口正在跑的任务停了")
        thread.join(WAIT)
    finally:
        panel.deleteLater()
        _pump_deferred()

    result = box["result"]
    assert (result.status, result.code) == ("completed", "ok"), result
    assert service.stopped_calls == 1, "本窗口的模型流照旧要停"


@_needs_windows
def test_p0_b_stopping_one_window_leaves_another_windows_pending_confirm_alone(tmp_path):
    """B 窗口的待确认请求不许被 A 窗口的停止关掉（关掉 = 替用户撤掉了别人的授权框）。"""
    config_dir, workspace = _exec_dirs(tmp_path)
    broker = confirm_module.ManualConfirmBroker()
    coordinator = make_coordinator(
        config_dir=str(config_dir), workspace_root=str(workspace), broker=broker)
    coordinator.request_turn_supersede("t-b")
    thread, box = run_in_thread(lambda: coordinator.submit(submission(
        {"argv": (PYTHON, "-c", "pass"), "timeout_s": 30}, turn_uid="t-b")))
    broker.wait_until_asked(after=0)
    request_id = broker.presentations()[-1].request_id
    assert broker.is_waiting(request_id)

    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel._active_runtime = types.SimpleNamespace(
            exec_coordinator=coordinator, turn_uid="t-a")
        panel._set_busy(True)
        panel.stop_button.click()
        assert coordinator.turn_uid == "t-b", f"当前回合被换掉了：{coordinator.turn_uid}"
        assert broker.is_waiting(request_id), "停止把另一个窗口的确认框关掉了"
        assert broker.answer(request_id, confirm_module.DECISION_ALLOW), (
            "确认框已经不是可答状态（等于替用户拒了别人的授权）")
        thread.join(WAIT)
    finally:
        panel.deleteLater()
        _pump_deferred()

    result = box["result"]
    assert (result.status, result.code) == ("completed", "ok"), result


# ------------------------------------------------------------------ P1-2：发布后刷新徽标
# 外部写盘（独立设置进程 / watcher reload）之后只刷聊天窗，助手面板的顶部事实与免确认
# 徽标停在旧值。契约：配置发布完成统一通知**已存在**的面板只刷新状态——不许顺手
# `settings_drawer.refresh()`（那会把用户还没保存的草稿吞掉）。


def test_p1_2_an_external_publish_refreshes_the_badge_without_eating_drafts(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        assert cfg.save() is True
        panel.open_settings()
        drawer = panel.settings_drawer
        assert drawer is not None
        drawer.rows["chat_agent_tool_rounds"].setValue(3)  # 用户改了还没保存
        badge = _badge(panel)
        assert badge is not None and badge.isHidden()

        # 外部写者（独立设置进程）把档位打开，主进程收到一次发布
        other = Config(base=tmp_path)
        other.set("chat_agent_exec_trust_mode", "always")
        assert other.save() is True
        cfg.reload()
        assert live_panels.refresh_all() >= 1

        assert not badge.isHidden(), "外部发布之后徽标必须跟上（现在还是旧结论）"
        assert drawer.rows["chat_agent_tool_rounds"].value() == 3, (
            "刷新状态把抽屉草稿吞了（这等于替用户撤销了他的改动）")
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_p1_2b_a_revocation_is_not_blocked_by_an_unsaved_draft(tmp_path):
    """复审第二轮 P1-2：撤权不能被「还有别的未保存草稿」挡住。

    设置面是 `SlotRoutedConfig`（主配置 + 每宠档案两路）。主配置有未保存草稿时
    `reload()` 跳过 `_main.reload()`（保住编辑基线），于是外部入口已经把档位关掉，
    本进程却仍读旧基线：broker 继续自动批准、徽标继续亮着。契约：**授权发布必须独立
    于表单草稿同步**，徽标与 broker 读同一份**已提交**授权状态。
    """
    from pet.chat.exec_trust import trust_active
    from pet.settings_slot_config import route_settings_config

    main = Config(base=tmp_path)
    main.set("chat_agent_exec_trust_mode", "always")
    assert main.save() is True

    cfg = route_settings_config(Config(base=tmp_path, instance_id="slot-0"))
    panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
    try:
        panel.refresh_status()
        badge = _badge(panel)
        assert trust_active(cfg) is True
        assert not badge.isHidden()

        # 用户在这张表单里改了别的设置还没保存（与授权无关的草稿）
        cfg.set("chat_agent_tool_rounds", 3)
        assert cfg._pending_main, "用例前提：主配置这一路有未保存草稿"

        # 外部入口（独立设置进程）把免确认关掉
        other = Config(base=tmp_path)
        other.set("chat_agent_exec_trust_mode", "confirm")
        assert other.save() is True

        cfg.reload()
        assert trust_active(cfg) is False, "撤权被未保存草稿挡住了"
        panel.refresh_status()
        assert badge.isHidden(), "撤权之后徽标必须消失（它与 broker 读同一份已提交值）"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ P1-3：草稿不丢
# `open_settings()` 每次重开都走一次 `refresh()`（按配置重填控件），于是"改人设 / 改写入
# 目录 → 收起抽屉 → 再打开"的改动当场消失，**没有任何提示**——用户没点过「保存」，磁盘上
# 一个字节都没写，界面却回到了旧值。契约：草稿归控件，只有「保存」或「撤销改动」才回读配置。

DRAFT_PERSONA = "你是我的助理，说话短一点"


def test_p1_3_collapsing_the_drawer_keeps_the_persona_draft_and_flags_it(tmp_path):
    panel, _, cfg = _panel(tmp_path)
    try:
        assert cfg.save() is True
        panel.open_settings()
        drawer = panel.settings_drawer
        drawer.persona_edit.setPlainText(DRAFT_PERSONA)
        drawer.rows["chat_agent_write_root"].setText(str(tmp_path / "ws"))

        panel.open_settings()                       # 再点一次 = 收起
        assert panel.drawer_page() == ""
        assert "未保存" in panel.settings_button.text(), (
            "收起之后侧轨要能看出还有没保存的改动（否则就是无声丢草稿）")

        panel.open_settings()                       # 重开
        assert panel.drawer_page() == "settings"
        assert drawer.persona_edit.toPlainText() == DRAFT_PERSONA, "重开抽屉把草稿吞了"
        assert drawer.rows["chat_agent_write_root"].text().endswith("ws")
        assert not drawer.save_status.isHidden()
        assert "未保存" in drawer.save_status.text()
        assert cfg.get("assistant_persona") == "", "草稿不许悄悄写进配置（用户没点保存）"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_p1_3_switching_to_the_task_log_and_back_keeps_the_draft(tmp_path):
    panel, _, _ = _panel(tmp_path)
    try:
        panel.open_settings()
        drawer = panel.settings_drawer
        drawer.persona_edit.setPlainText(DRAFT_PERSONA)

        panel.open_task_log()                       # 切页（抽屉不关）
        assert panel.drawer_page() == "task_log"
        panel.open_settings()                       # 切回设置页
        assert panel.drawer_page() == "settings"
        assert drawer.persona_edit.toPlainText() == DRAFT_PERSONA

        panel.close_drawer()                        # 收起再打开
        panel.open_settings()
        assert drawer.persona_edit.toPlainText() == DRAFT_PERSONA
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_p1_3_closing_the_panel_hands_the_draft_to_the_next_panel(tmp_path):
    """关窗口不是"放弃"的同义词：没保存的草稿要留给下一次打开的助手（本次运行内）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.open_settings()
        panel.settings_drawer.persona_edit.setPlainText(DRAFT_PERSONA)
        panel.close()
        _pump_deferred()

        second, _service, cfg = _panel(tmp_path)
        try:
            # 抽屉还没打开，侧轨就该看得见"还有没保存的改动"
            assert "未保存" in second.settings_button.text()
            second.open_settings()
            drawer = second.settings_drawer
            assert drawer.persona_edit.toPlainText() == DRAFT_PERSONA, "关窗把草稿静默丢了"
            assert not drawer.save_status.isHidden()
            assert "未保存" in drawer.save_status.text()
            assert cfg.get("assistant_persona") == ""
        finally:
            second.close()
            if shiboken6.isValid(second):
                second.deleteLater()
            _pump_deferred()
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_p1_3_saving_clears_the_rail_flag(tmp_path):
    panel, _, _ = _panel(tmp_path)
    try:
        panel.open_settings()
        drawer = panel.settings_drawer
        drawer.persona_edit.setPlainText(DRAFT_PERSONA)
        panel.close_drawer()
        assert "未保存" in panel.settings_button.text()

        assert drawer.save() is True
        assert panel.settings_button.text() == "设置", "保存成功之后侧轨还在喊未保存"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 会话管理
# 参照 Kimi Code 的会话列表：行内改名、真删（二次确认、默认取消）、搜索、复制路径。
# 这里钉的是**产品行为**：编辑器从 `session_rename_editor()` 拿、菜单从
# `build_session_menu()` 拿，改名/删除都走公开入口，不戳控件内部实现。


def _row_of_session(panel, session_id: str) -> int:
    for row in range(panel.session_list.count()):
        item = panel.session_list.item(row)
        if item is not None and item.data(Qt.ItemDataRole.UserRole) == session_id:
            return row
    return -1


def _session_labels(panel) -> list[str]:
    return [panel.session_list.item(row).text() for row in range(panel.session_list.count())]


def _seed_sessions(cfg, rows) -> list[str]:
    """按 (自定义标题, 首条用户消息) 造会话并落盘；返回 id（按造的顺序）。"""
    store = asst_session.store(cfg)
    ids = []
    for title, message in rows:
        session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
        session.custom_title = title
        session.messages = [ChatMessage("user", message, message_id=f"m-{session.session_id}")]
        store.save(session)
        ids.append(session.session_id)
    store.flush()
    return ids


def _menu_action(menu, text: str):
    for action in menu.actions():
        if action.text() == text:
            return action
    return None


def _open_rename(panel, session_id: str):
    """把面板显示出来、排好版，再开那一条的就地改名编辑器。"""
    panel.show()
    _pump_deferred()
    panel.refresh_sessions()
    _pump_deferred()
    assert panel.begin_session_rename(session_id) is True, "没能进入就地改名"
    editor = panel.session_rename_editor()
    assert editor is not None, "没有出现就地改名的编辑器"
    return editor


def test_session_rename_commits_in_place_and_survives_a_restart(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("", "把下载里的截图归档")])
        editor = _open_rename(panel, session_id)
        editor.setText("每周归档")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        _pump_deferred()

        assert panel.session_rename_editor() is None, "回车之后编辑器要收掉"
        assert _session_labels(panel) == ["每周归档"]
        asst_session.store(cfg).flush()
        stored = asst_session.store(cfg).load(session_id, asst_session.character_id())
        assert stored is not None and stored.custom_title == "每周归档"

        second, _s2, _c2 = _panel(tmp_path)
        try:
            second.show()
            _pump_deferred()
            assert _session_labels(second) == ["每周归档"], "重启后仍要读到新名字"
        finally:
            second.close()
            if shiboken6.isValid(second):
                second.deleteLater()
            _pump_deferred()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_rename_escape_keeps_the_stored_title(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("", "整理报价单")])
        editor = _open_rename(panel, session_id)
        editor.setText("改了一半就跑")
        QTest.keyClick(editor, Qt.Key.Key_Escape)
        _pump_deferred()

        assert panel.session_rename_editor() is None
        assert _session_labels(panel) == ["整理报价单"]
        asst_session.store(cfg).flush()
        stored = asst_session.store(cfg).load(session_id, asst_session.character_id())
        assert stored is not None and stored.custom_title == ""
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_rename_with_a_blank_title_falls_back_to_the_default(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("自定的名字", "整理桌面上的报价单")])
        editor = _open_rename(panel, session_id)
        editor.setText("   ")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        _pump_deferred()

        labels = _session_labels(panel)
        assert labels == ["整理桌面上的报价单"], "空标题退回默认标题（首条用户消息）"
        assert all(label.strip() for label in labels), "不许出现空行"
        asst_session.store(cfg).flush()
        stored = asst_session.store(cfg).load(session_id, asst_session.character_id())
        assert stored is not None and stored.custom_title == ""
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_delete_confirm_defaults_to_cancel_and_cancel_keeps_the_file(
        tmp_path, monkeypatch):
    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("归档", "归档截图")])
        panel.refresh_sessions()

        box = panel._build_delete_dialog("归档")
        try:
            assert box.defaultButton() is not None
            assert box.defaultButton().text() == "取消", "确认框的默认按钮必须是取消"
            assert box.escapeButton() is box.defaultButton(), "Esc 也要落到取消"
            assert box.defaultButton() is not box._delete_button
        finally:
            box.deleteLater()

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: False)
        assert panel.delete_session(session_id) is False
        assert _row_of_session(panel, session_id) >= 0
        asst_session.store(cfg).flush()
        assert asst_session.has_session_file(cfg, session_id), "取消不能删掉文件"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_delete_removes_the_file_and_moves_to_the_next_row(tmp_path, monkeypatch):
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [
            ("第一条", "第一条消息"),
            ("第二条", "第二条消息"),
            ("第三条", "第三条消息"),
        ])
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        order = [
            panel.session_list.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(panel.session_list.count())
        ]
        assert sorted(order) == sorted(ids)
        middle = order[1]
        panel.select_session(middle)
        assert panel._current_session_id() == middle

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: True)
        assert panel.delete_session(middle) is True
        _pump_deferred()

        assert _row_of_session(panel, middle) == -1, "列表里不许还留着"
        asst_session.store(cfg).flush()
        assert not asst_session.has_session_file(cfg, middle)
        assert not asst_session.session_path(cfg, middle).with_suffix(".meta").exists()
        assert panel._current_session_id() == order[2], "删掉当前这条要切到列表里的下一条"
        assert panel.session_list.currentRow() == 1
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_deleting_the_only_session_falls_back_to_the_empty_state(tmp_path, monkeypatch):
    panel, _service, cfg = _panel(tmp_path)
    try:
        (only,) = _seed_sessions(cfg, [("唯一一条", "唯一一条消息")])
        panel.refresh_sessions()
        panel.select_session(only)

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: True)
        assert panel.delete_session(only) is True
        _pump_deferred()

        assert panel.session_list.count() == 0
        assert not panel.rail_empty.isHidden()
        assert panel.rail_empty.text() == "还没有会话"
        assert panel._current_session_id() != only
        assert panel.empty_state_visible(), "没有下一条就回到空态"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a_running_session_cannot_be_deleted(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service, "长任务")
        session_id = panel.session.session_id
        assert panel._busy is True
        row = _row_of_session(panel, session_id)
        assert row >= 0, "开跑就落盘了，列表里应该能看到这一条"

        item = panel.session_list.item(row)
        assert bool(item.data(asst_chrome.BUSY_ROLE)) is True, "在跑的那行要有活动标记"
        kinds = [
            kind
            for kind, _rect in asst_chrome.rail_row_actions(
                panel.session_list.visualItemRect(item), busy=True)
        ]
        assert asst_chrome.ACTION_DELETE not in kinds, "在跑的会话不给删除键"
        assert asst_chrome.ACTION_RUNNING in kinds

        menu = panel.build_session_menu(session_id)
        try:
            action = _menu_action(menu, "删除会话")
            assert action is not None
            assert action.isEnabled() is False, "菜单里要置灰"
            assert action.toolTip(), "置灰要说明原因"
        finally:
            menu.deleteLater()

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: True)
        assert panel.delete_session(session_id) is False, "直调 API 也必须拒绝"
        asst_session.store(cfg).flush()
        assert asst_session.has_session_file(cfg, session_id)
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_search_matches_title_and_first_message_ignoring_case(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [
            ("Weekly Report", "随便看看"),
            ("归档", "把 Quarterly-REPORT.pdf 归到文档"),
            ("读一份资料", "读一下设计稿"),
        ])
        panel.refresh_sessions()
        assert len(_session_labels(panel)) == 3

        panel.session_search.setText("weekly")
        assert _session_labels(panel) == ["Weekly Report"], "标题命中且大小写无关"

        panel.session_search.setText("report")
        assert set(_session_labels(panel)) == {"Weekly Report", "归档"}, "首条用户消息也算"

        panel.session_search.setText("REPORT")
        assert set(_session_labels(panel)) == {"Weekly Report", "归档"}, "大小写无关"

        asst_session.store(cfg).flush()
        for session_id in ids:
            assert asst_session.has_session_file(cfg, session_id), "搜索不许动数据"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_search_empty_state_and_clearing_restores(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed_sessions(cfg, [("归档", "归档截图"), ("读一份资料", "读一下设计稿")])
        panel.refresh_sessions()

        panel.session_search.setText("没有这条")
        assert panel.session_list.count() == 0
        assert not panel.rail_empty.isHidden()
        assert panel.rail_empty.text() == "没有找到会话"

        panel.session_search.clear()
        assert len(_session_labels(panel)) == 2
        assert panel.rail_empty.isHidden()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_menu_copies_the_path_only_for_sessions_on_disk(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        (saved,) = _seed_sessions(cfg, [("归档", "归档截图")])
        panel.refresh_sessions()

        menu = panel.build_session_menu(saved)
        try:
            action = _menu_action(menu, "复制路径")
            assert action is not None
            action.trigger()
            assert QGuiApplication.clipboard().text() == str(
                asst_session.session_path(cfg, saved))
        finally:
            menu.deleteLater()

        # 还没落盘的会话：不许给它造一个假路径
        panel.new_session()
        unsaved = panel.session.session_id
        assert asst_session.has_session_file(cfg, unsaved) is False
        menu = panel.build_session_menu(unsaved)
        try:
            assert _menu_action(menu, "复制路径") is None
            assert _menu_action(menu, "重命名") is not None
            assert _menu_action(menu, "删除会话") is not None
        finally:
            menu.deleteLater()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_rail_actions_keep_the_title_elided_at_860(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        long_title = "把下载文件夹里的截图按月份归档并生成一份清单备用"
        _seed_sessions(cfg, [(long_title, long_title)])
        panel.resize(860, 580)
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        _pump_deferred()
        panel.session_list.setCurrentRow(0)
        _pump_deferred()

        delegate = panel.session_list.itemDelegate()
        item = panel.session_list.item(0)
        rect = panel.session_list.visualItemRect(item)
        assert rect.width() > 100 and rect.height() > 10, "行要先被真正排版"

        kinds = [kind for kind, _r in asst_chrome.rail_row_actions(rect, busy=False)]
        assert kinds == [asst_chrome.ACTION_MENU, asst_chrome.ACTION_DELETE]

        base_font = panel.session_list.font()
        area = delegate.title_rect(rect, actions_visible=True)
        assert area.width() >= 40, "让位给按钮之后标题仍要放得下几个字"
        shown = delegate.elided_title(
            long_title[:asst_panel.TITLE_CHARS], rect, base_font, actions_visible=True)
        assert shown.endswith("…"), "长标题必须被省略号截断"
        advance = QFontMetrics(delegate.title_font(base_font)).horizontalAdvance(shown)
        assert advance <= area.width() + 1
        assert panel.session_list.horizontalScrollBar().maximum() == 0, "不许横向溢出"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_hover_buttons_only_show_on_the_hovered_or_selected_row(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息")])
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        _pump_deferred()

        viewport = panel.session_list.viewport()
        assert panel.rail_hover_row() == -1, "鼠标没进来之前不该有行内按钮"

        rect = panel.session_list.visualItemRect(panel.session_list.item(0))
        QTest.mouseMove(viewport, rect.center())
        _pump_deferred()
        assert panel.rail_hover_row() == 0
        assert panel.session_list.property(asst_chrome.HOVER_ROW_PROPERTY) == 0, (
            "委托画按钮与命中判定必须读同一处悬停行")

        QTest.mouseMove(viewport, QPoint(rect.center().x(), rect.bottom() + 40))
        _pump_deferred()
        assert panel.rail_hover_row() == -1, "移开之后按钮要收回去"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_row_delete_button_deletes_that_row_without_changing_the_selected_one(
        tmp_path, monkeypatch):
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息")])
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        _pump_deferred()
        current_before = panel.session_list.currentRow()
        target = panel.session_list.item(0).data(Qt.ItemDataRole.UserRole)
        rect = panel.session_list.visualItemRect(panel.session_list.item(0))
        viewport = panel.session_list.viewport()
        delete_box = [
            box for kind, box in asst_chrome.rail_row_actions(rect, busy=False)
            if kind == asst_chrome.ACTION_DELETE
        ][0]

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: True)
        QTest.mouseMove(viewport, rect.center())
        _pump_deferred()
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=delete_box.center().toPoint())
        _pump_deferred()

        assert _row_of_session(panel, target) == -1, "点了哪一行的删除键就删哪一条"
        assert panel.session_list.count() == 1
        assert panel.session_list.currentRow() == current_before, "删别人不该顺带切走当前会话"
        asst_session.store(cfg).flush()
        assert not asst_session.has_session_file(cfg, target)
        assert asst_session.has_session_file(cfg, ids[0] if target == ids[1] else ids[1])
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_double_click_on_a_row_starts_the_inline_rename(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("老名字", "老名字的消息")])
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        _pump_deferred()

        viewport = panel.session_list.viewport()
        rect = panel.session_list.visualItemRect(panel.session_list.item(0))
        QTest.mouseMove(viewport, rect.center())
        _pump_deferred()
        QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, pos=rect.center())
        _pump_deferred()

        editor = panel.session_rename_editor()
        assert editor is not None, "双击一条会话要能就地改名"
        assert editor.text() == "老名字"
        editor.setText("新名字")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        _pump_deferred()
        assert _session_labels(panel) == ["新名字"]
        asst_session.store(cfg).flush()
        assert asst_session.store(cfg).load(
            session_id, asst_session.character_id()).custom_title == "新名字"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# --------------------------------------------------------------- B5 侧轨分组
def _set_metas(panel, rows) -> list[str]:
    """直接换掉面板手里的元信息快照：分组只看 `updated_at`，不必为日期造磁盘文件。

    （`SessionStore.save()` 会把 `updated_at` 改写成"此刻"，所以走真实落盘造不出
    「20 天前」的会话；分组是显示层判定，这里就按显示层的输入来测。）
    """
    from datetime import datetime, timedelta, timezone

    from pet.chat.session_store import SessionMeta

    now = datetime.now(timezone.utc)
    metas = []
    for index, (title, days_ago) in enumerate(rows):
        stamp = (now - timedelta(days=days_ago)).isoformat()
        metas.append(SessionMeta(
            session_id=f"s-{index}", character_id="assistant",
            created_at=stamp, updated_at=stamp,
            custom_title=title, preview=title))
    panel._session_metas = metas
    panel._rebuild_session_rows()
    return [meta.session_id for meta in metas]


def _rail_rows(panel) -> list[tuple[str, str]]:
    """侧轨每一行的 (种类, 文案)：`group` = 组头，`session` = 会话行。"""
    out: list[tuple[str, str]] = []
    for row in range(panel.session_list.count()):
        item = panel.session_list.item(row)
        if item is None:
            continue
        if item.data(asst_chrome.GROUP_ROLE):
            out.append(("group", str(item.data(asst_chrome.GROUP_ROLE))))
        else:
            out.append(("session", item.text()))
    return out


def test_b5_the_rail_groups_today_and_earlier(tmp_path):
    """§3 侧轨：按「今天 / 更早」分组；两组都在时才出现组头，组头不接点击。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _set_metas(panel, [("今天的一条", 0), ("今天又一条", 0), ("上个月的一条", 20)])
        rows = _rail_rows(panel)
        assert rows[0] == ("group", "今天"), rows
        assert rows[1][0] == "session" and rows[2][0] == "session"
        assert rows[3] == ("group", "更早"), rows
        assert rows[4][0] == "session"
        # 组头行不是会话：没有会话 id、不选中
        header = panel.session_list.item(0)
        assert not header.data(Qt.ItemDataRole.UserRole)
        assert not (header.flags() & Qt.ItemFlag.ItemIsSelectable), "组头不能被选中"
        # 高度：组头比会话行矮一档
        assert panel.session_list.visualItemRect(header).height() == asst_chrome.GROUP_HEADER_HEIGHT
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_b5_a_single_group_shows_no_group_header(tmp_path):
    """只有一组时不摆组头（否则「今天」这两个字只是一层没必要的壳）。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _set_metas(panel, [("今天的一条", 0), ("今天又一条", 0)])
        assert [kind for kind, _text in _rail_rows(panel)] == ["session", "session"]

        _set_metas(panel, [("今天的一条", 0), ("今天又一条", 0), ("很久以前", 30)])
        assert [text for kind, text in _rail_rows(panel) if kind == "group"] == ["今天", "更早"]
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_b5_search_shows_the_hit_count_instead_of_group_headers(tmp_path):
    """搜索非空时显示「找到 N 条」；此时不再摆今天/更早（结果不是按时间读的）。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _set_metas(panel, [("归档截图", 0), ("整理归档", 20), ("读资料", 0)])
        assert panel.recent_label.isHidden(), "没有搜索时不显示计数（组头已经说明分组）"

        panel.session_search.setText("归档")
        assert panel.recent_label.text() == "找到 2 条", panel.recent_label.text()
        assert not panel.recent_label.isHidden()
        assert [kind for kind, _text in _rail_rows(panel)] == ["session", "session"]

        panel.session_search.setText("没有这条")
        assert panel.recent_label.text() == "找到 0 条"
        assert panel.rail_empty.text() == "没有找到会话"

        panel.session_search.clear()
        assert panel.recent_label.isHidden()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_b5_the_session_title_is_thirteen_and_the_time_stays_twelve(tmp_path):
    """§3 侧轨：会话标题 13/500，相对时间 12——两级字号分得开。"""
    from PySide6.QtGui import QFont

    delegate = asst_chrome.RailItemDelegate()
    try:
        base = QFont(app.font())
        title = delegate.title_font(base)
        clock = delegate.time_font(base)
        assert title.pixelSize() == 13 and title.weight() == QFont.Weight.Medium
        assert clock.pixelSize() == 12
    finally:
        delegate.deleteLater()


# --------------------------------------------------------------- B8 空态构图
def test_b8_the_empty_state_hugs_the_content_axis_and_starts_at_the_top(tmp_path):
    """§3 空态：贴内容轴左对齐（32），不再整体居中（下方约 200px 的死区）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        empty = panel.empty_state
        margins = empty.layout().contentsMargins()
        assert (margins.left(), margins.right()) == (32, 32), margins
        holder = empty._holder
        avatar_x = empty.avatar.mapTo(empty, QPoint(0, 0)).x()
        title_x = empty.title.mapTo(empty, QPoint(0, 0)).x()
        assert avatar_x == title_x == margins.left(), (avatar_x, title_x)
        # 从顶上开始排：头像顶部离空态顶端不超过一个上内边距 + 一点呼吸
        top = empty.avatar.mapTo(empty, QPoint(0, 0)).y()
        assert top <= margins.top() + 8, top
        # 剩余空间由 stretch 吸收（下方留白远大于上方）
        bottom_gap = empty.height() - (
            holder.mapTo(empty, QPoint(0, holder.height())).y())
        assert bottom_gap > top + 60, (bottom_gap, top)
        # 右侧不再是一片空白死区：卡片列吃满可用宽度
        assert holder.width() >= empty.width() - margins.left() - margins.right() - 1
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_b8_three_cards_stay_in_one_row_at_both_widths(tmp_path):
    """860 档按**可用宽度**判折行：实测 570 ≥ 564（三张 180 + 两个 12），仍横排。"""
    panel, _, _ = _panel(tmp_path)
    try:
        measured = {}
        for width, height, expected in ((940, 680, 202), (860, 580, 182)):
            panel.resize(width, height)
            panel.show()
            app.processEvents()
            empty = panel.empty_state
            assert empty.cards_stacked() is False, (width, "三张卡要横排")
            widths = [card.width() for card in empty.cards]
            assert len(widths) == 3
            for card_width in widths:
                assert abs(card_width - expected) <= 6, (width, widths)
            for card in empty.cards:
                assert card.height() == 96, (width, card.height())
            measured[width] = (empty.width(), widths)
        # 窗口高没有被空态顶上去（860 档仍是 580）
        panel.resize(860, 580)
        app.processEvents()
        assert panel.size().height() == 580
        # 实测可用宽写进报告：940 → 630 / 860 → 570
        assert measured[940][0] - 64 == 630, measured[940]
        assert measured[860][0] - 64 == 570, measured[860]
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_b8_the_wrap_threshold_is_the_width_three_cards_really_need():
    """折行判据 = 三张卡的最小宽度 + 两个间距（564），并且按**可用宽度**比。"""
    from pet.assistant import cards as cards_mod

    needed = 3 * 180 + 2 * 12
    assert cards_mod._CARDS_ROW_MIN_WIDTH == needed, cards_mod._CARDS_ROW_MIN_WIDTH
    standalone = asst_cards.AssistantEmptyState()
    try:
        available = 570
        standalone._relayout_for(available)
        assert standalone.cards_stacked() is False, "860 档的可用宽够横排"
        standalone._relayout_for(needed - 1)
        assert standalone.cards_stacked() is True, "差一点就折行（不硬塞）"
        standalone._relayout_for(needed)
        assert standalone.cards_stacked() is False
    finally:
        standalone.deleteLater()
        _pump_deferred()


# ------------------------------------------------- 重开旧会话：还原工作单
def test_reopening_a_session_rebuilds_the_steps_and_the_delivery_lines(tmp_path):
    """重开旧会话要还原**这一轮做了什么**：步骤行、水线、交付语、卡头摘要。

    落盘口径：终态那次保存把 `thinking.record` 与 `steps_text()` 一起写进
    `message.activity`（见 `_bubble_records`），所以重开时这些字段确实在。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "把截图归档")
        service.activity.emit(rid, "status", "📁 看完目录 下载（42 项）")
        service.activity.emit(rid, "status", "✍️ 写完 归档清单.md")
        service.activity.emit(rid, "status", "📦 移动完 截图 → 图片/截图")
        service.finished.emit(rid, "归档完了。")
        _pump_deferred()
        session_id = panel.session.session_id
        original = panel._bubbles[-1]
        assert len(original.steps.lines()) == 3

        # 换一个面板读同一条会话（= 关掉再打开）
        fresh, _service2, _cfg2 = _panel(tmp_path)
        try:
            fresh.resize(940, 680)
            fresh.show()
            fresh.select_session(session_id)
            _pump_deferred()
            restored = fresh._bubbles[-1]
            assert restored.steps.lines() == original.steps.lines(), "步骤行要还原（含 glyph 原文）"
            assert len(restored.steps.steps()) == 3
            # 终态折叠成「3 步 ›」，并且它在卡头里
            assert restored.steps.collapsed()
            assert restored.steps.summary_text() == "3 步 ›"
            assert restored.head.isAncestorOf(restored.steps.toggle)
            # 水线按完成步数上涨（3/3 → 满），不是 0
            assert restored.waterline.progress_ratio() == 1.0
            # 三行交付语至少"动了什么"这一行还原得出来（写类动作 3 次）
            facts = dict(restored.facts.rows())
            assert "动了什么" in facts, facts
            assert "写文件" in facts["动了什么"] and "移动文件" in facts["动了什么"]
            # 卡头状态签照常显示
            assert restored.state_tag.text() == "做完了"
            assert not restored.state_tag.isHidden()
        finally:
            fresh.close()
            fresh.deleteLater()
            _pump_deferred()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_reopening_a_failed_session_restores_the_reason_line(tmp_path):
    """失败的重开：结论行、失败签、红水线、步骤都要回来（详情原文一字不改）。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑一下测试")
        service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：pytest -q")
        service.error.emit(rid, "provider 返回 429：当前额度不足")
        _pump_deferred()
        session_id = panel.session.session_id
        original = panel._bubbles[-1]

        fresh, _service2, _cfg2 = _panel(tmp_path)
        try:
            fresh.resize(940, 680)
            fresh.show()
            fresh.select_session(session_id)
            _pump_deferred()
            restored = fresh._bubbles[-1]
            assert restored.state() == asst_cards.STATE_FAILED
            assert restored.state_tag.text() == "没做成"
            assert restored.waterline.mode() == asst_cards.STATE_FAILED
            assert "额度" in restored.conclusion(), restored.conclusion()
            assert restored.details_text().strip(), "复制详情要有内容"
            assert len(restored.steps.lines()) == len(original.steps.lines())
            assert restored.steps.collapsed()
        finally:
            fresh.close()
            fresh.deleteLater()
            _pump_deferred()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_reopening_a_session_that_persisted_no_steps_says_nothing_it_cannot_know(tmp_path):
    """没有步骤的旧消息：不编步骤、不编水线比例（如实为空）。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        store = asst_session.store(cfg)
        session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
        session.messages = [
            ChatMessage("user", "早前那句话", message_id="m-1"),
            ChatMessage("assistant", "早前那次的回答", reasoning="", activity=[]),
        ]
        store.save(session)
        store.flush()
        panel.resize(940, 680)
        panel.show()
        panel.select_session(session.session_id)
        _pump_deferred()
        bubble = panel._bubbles[-1]
        assert bubble.steps.lines() == []
        # 水线比例与"在线跑完的一轮"同一条口径（完成 → 满格），不为重开另立一套
        live = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "早前那次的回答")
        try:
            live.finish("早前那次的回答")
            assert bubble.waterline.progress_ratio() == live.waterline.progress_ratio()
        finally:
            live.deleteLater()
        assert dict(bubble.facts.rows()) == {}
        assert bubble.steps.toggle.isHidden()
        assert bubble.state_tag.text() == "做完了"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
