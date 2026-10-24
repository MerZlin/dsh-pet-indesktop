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
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import shiboken6  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.chat.activity_view import (  # noqa: E402
    THINKING_DONE_TITLE_TEXT,
    THINKING_TITLE_TEXT,
)
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402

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


def test_header_shows_the_model_and_the_workspace_as_plain_facts(tmp_path):
    """顶部是**轻量事实**（模型 · 工作区），不是"权限 只读"那种警句。"""
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_enabled", False)
        cfg.set("chat_agent_exec", False)
        panel.refresh_status()
        header = panel.status_text()
        assert cfg.chat_settings().active_config.model in header
        assert "工作区" in header and "只读" in header
        assert "权限" not in header, "顶部的警句式『权限 …』已经撤掉"
        assert header == panel.status_label.text()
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
        assert panel.status_label.toolTip() == "", "执行关掉后连悬停说明也不该挂着"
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
        assert state.startswith("失败")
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
        assert panel.state_text().startswith("失败"), "失败事实照旧显示"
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
        # 抽屉贴着主区右缘，且是覆盖在主区之上的子控件（不在布局里）
        assert panel.drawer.parent() is panel.main_frame
        assert panel.drawer.x() + panel.drawer.width() == panel.main_frame.width()
        # 遮罩盖住主区（点它关闭）
        assert panel.scrim.isVisible()
        assert panel.scrim.geometry() == panel.main_frame.rect()

        # 860 宽时抽屉仍覆盖，宽度在 360–380
        panel.resize(860, 580)
        app.processEvents()
        assert panel.rail_visible()
        assert 360 <= panel.drawer.width() <= 380, panel.drawer.width()
        assert panel.drawer.x() + panel.drawer.width() == panel.main_frame.width()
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


def test_steps_are_a_timeline_that_collapses_after_the_turn(tmp_path):
    """步骤是**时间线**：去掉文本里的表情前缀、区分进行中/完成，整轮结束后折叠。

    复审 P0-4：文本前缀（agent_progress 播报带的 glyph）与自绘标记各画一个 ✓；
    没有真竖线；也没有"完成就收起来"的能力。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "读一下下载目录")
        service.activity.emit(rid, "status", "📁 正在查看目录：下载")
        service.activity.emit(rid, "status", "📁 看完目录 下载（42 项）")
        app.processEvents()
        bubble = _last_bubble(panel)
        rows = bubble.steps._rows
        assert len(rows) == 2
        # 表情前缀只出现在数据里，屏幕上不再显示第二个标记
        assert bubble.steps.lines()[0].startswith("📁")
        shown = rows[0].findChild(QWidget, "assistant-step-text").text()
        assert "📁" not in shown and "正在查看目录" in shown
        assert rows[0].property("kind") == asst_cards.STEP_RUNNING
        assert rows[1].property("kind") == asst_cards.STEP_OK
        # 进行中的行还没结束时是展开的
        assert not bubble.steps.collapsed()

        service.finished.emit(rid, "看完了")
        app.processEvents()
        assert bubble.steps.collapsed(), "整轮结束后步骤要收起来"
        assert "全部完成" in bubble.steps.summary_text()
        assert "2 步" in bubble.steps.summary_text()
        # 数据一条都没丢（落盘与展开都靠它）
        assert len(bubble.steps.lines()) == 2

        bubble.steps.toggle.click()
        app.processEvents()
        assert not bubble.steps.collapsed()
        assert len([r for r in bubble.steps._rows if not r.isHidden()]) == 2
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_failed_turn_leads_with_a_conclusion_and_copies_details(tmp_path):
    """失败态：消息格先给结论、技术细节降级为小字灰色，并可一键复制详情。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑一下测试")
        long_reason = ("provider 返回 429：当前额度不足（请求 id 2f7c9a…）；"
                       "已重试 2 次，最后一次在 12:41:07 放弃。")
        service.error.emit(rid, long_reason)
        app.processEvents()
        bubble = _last_bubble(panel)
        # 结论在前，技术细节在后
        assert bubble.conclusion() and "额度" in bubble.conclusion()
        assert "没有" in bubble.conclusion()
        detail = bubble.detail_text()
        assert long_reason in detail, "技术细节必须原文保留"
        assert bubble.detail_label.property("tier") == "detail"
        # 底部状态行只留短状态，不再把整段原因贴在那里
        assert panel.state_text() == "失败"
        # 复制详情
        assert bubble.copy_button.isEnabled()
        bubble.copy_button.click()
        app.processEvents()
        from PySide6.QtGui import QGuiApplication

        copied = QGuiApplication.clipboard().text()
        assert long_reason in copied
        assert bubble.conclusion() in copied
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


def test_pet_thumbnail_comes_from_the_pet_window(tmp_path):
    """品牌、空态、消息里三处头像都是**当前桌宠缩略图**（同一个类、同一条取图链）。"""
    cfg = Config(base=tmp_path)
    service = _FakeService()
    pet = _FakePetWindow(_solid_pixmap())
    panel = asst_panel.AssistantPanel(cfg, service=service, pet_window=pet)
    try:
        assert panel.brand_mark.has_pixmap(), "侧栏品牌要用桌宠缩略图"
        assert panel.empty_state.avatar.has_pixmap(), "空态大图要用桌宠缩略图"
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


def test_pet_thumbnail_falls_back_to_the_idle_frame(tmp_path, monkeypatch):
    """宿主给不出图标时，退到当前角色 idle 首帧（真机第二档回退）。"""
    from PySide6.QtGui import QPixmap

    from pet.assistant import chrome

    monkeypatch.setattr(
        chrome, "_idle_frame_pixmap",
        lambda character_id, size: _solid_pixmap(max(8, size)))
    cfg = Config(base=tmp_path)
    service = _FakeService()
    pet = _FakePetWindow()  # icon_pixmap 返回空
    panel = asst_panel.AssistantPanel(cfg, service=service, pet_window=pet)
    try:
        assert panel.brand_mark.has_pixmap(), "第二档回退没接上"
        assert panel.empty_state.avatar.has_pixmap()
        sizes = chrome.pet_thumbnail(
            88, pet_window=pet, config=cfg, allow_idle_fallback=True)
        assert isinstance(sizes, QPixmap) and not sizes.isNull()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_pet_thumbnail_placeholder_without_a_pet_window(tmp_path):
    """没有桌宠宿主时是**简洁占位圆**（不画字印、不读鲸蛙图，也不去解 webm）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.brand_mark.has_pixmap() is False
        assert panel.empty_state.avatar.has_pixmap() is False
        for widget in (panel.brand_mark, panel.empty_state.avatar):
            assert widget.objectName() == "assistant-pet-avatar"
            # 占位也要能画出来（不许抛）
            assert not widget.grab().isNull()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_intent_cards_stack_when_the_column_is_narrow(tmp_path):
    """三张意图卡横向铺开，窄窗（<620）改竖排，避免把主区挤成窄柱。"""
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

    assert cards_mod._CARDS_ROW_MIN_WIDTH == 620, "阈值就是竖排的判据"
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
