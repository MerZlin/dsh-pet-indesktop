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
    """写能力打开之后顶部不再出现「只读」，执行开着时有「命令需确认」小 chip。"""
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_exec", True)
        panel.refresh_status()
        assert "只读" not in panel.status_text()
        assert panel.chip_visible()

        cfg.set("chat_agent_write_enabled", False)
        panel.refresh_status()
        assert "只读" in panel.status_text()

        cfg.set("chat_agent_exec", False)
        panel.refresh_status()
        assert not panel.chip_visible(), "执行关掉之后不该再挂着「命令需确认」"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_default_header_carries_no_safety_wall(tmp_path):
    """出厂默认（能写 + 执行开）下一个字的安全警告都没有，只有事实与一枚 chip。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.refresh_status()
        header = panel.status_text()
        assert "只读" not in header and "警告" not in header and "风险" not in header
        assert "可写" not in header and "可执行" not in header
        assert panel.chip_visible()
        assert panel.exec_chip.text() == "命令需确认"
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
        assert "timed out" in state
        for cute in ("呜呜", "嘤", "才不是", "嘻嘻"):
            assert cute not in state
        assert panel.input_enabled()
        # 失败也写进消息格的状态行，不只在顶部
        assert "失败" in _last_bubble(panel).steps_text()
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
        scroll = panel.drawer.findChild(QScrollArea, "assistant-drawer-scroll")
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
def test_empty_state_is_a_real_welcome_surface(tmp_path):
    """没消息时是空态：72px 头像 + 标题 + 三个建议 chip，而不是一片空白。"""
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.empty_state_visible()
        empty = panel.empty_state
        assert empty.avatar.width() == 72 and empty.avatar.height() == 72
        assert empty.title.text() == "今天要肥鱼帮你做什么？"
        assert empty.hint.text().strip(), "空态要有一行说明，不能只有标题"
        assert panel.suggestion_texts() == ["整理下载文件夹", "读一份资料", "定个提醒"]
        for chip in empty.chips:
            assert chip.objectName() == "assistant-suggestion"
            assert chip.isEnabled()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_suggestion_chip_fills_the_input_without_sending(tmp_path):
    """点建议 chip 只填入输入框（不自动发送）——发送与否是用户的决定。"""
    panel, service, _ = _panel(tmp_path)
    try:
        assert service.sent == []
        panel.empty_state.chips[0].click()
        app.processEvents()
        assert panel.input_text() == "整理下载文件夹"
        assert service.sent == [], "点建议不许替用户把消息发出去"
        assert panel.send_enabled(), "填进来之后发送键该是活的"
    finally:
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
    """用户消息右对齐、助手消息左对齐，宽度上限分别是 520 / 620。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "帮我看看下载文件夹")
        service.finished.emit(rid, "看完了")
        app.processEvents()
        user, assistant = panel._bubbles[0], panel._bubbles[1]
        assert user.role == asst_cards.ROLE_USER and user.alignment() == "right"
        assert assistant.role == asst_cards.ROLE_ASSISTANT
        assert assistant.alignment() == "left"
        assert user.width_cap() == asst_cards.USER_MAX_WIDTH
        assert assistant.width_cap() == asst_cards.ASSISTANT_MAX_WIDTH
        # 实际能占多宽 = min(角色上限, 消息区可用宽度)，任何时刻都不许超过角色上限
        assert user.surface.maximumWidth() <= asst_cards.USER_MAX_WIDTH
        assert assistant.surface.maximumWidth() <= asst_cards.ASSISTANT_MAX_WIDTH
        assert assistant.avatar is not None and assistant.avatar.width() == 22
        assert user.avatar is None, "用户这侧不要头像"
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


def test_header_and_sidebar_keep_their_names_for_visual_contract(tmp_path):
    """视觉契约的 objectName 与尺寸令牌（QSS 按这些名字走，测试也跟着钉住）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.objectName() == "assistant-window"
        assert panel.findChild(QWidget, "assistant-header").height() == 78
        assert panel.findChild(QWidget, "assistant-sidebar").width() == 210
        assert panel.settings_button.objectName() == "assistant-open-settings"
        assert panel.task_log_button.objectName() == "assistant-open-tasklog"
        assert panel.new_session_button.objectName() == "assistant-new-session"
        assert panel.send_button.objectName() == "assistant-send"
        assert panel.send_button.size().width() == 34
        assert panel.send_button.text() == "↑"
        assert panel.input.placeholderText() == "要肥鱼帮你做什么？ Enter 发送"
        assert panel.header_avatar.width() == 36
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

    # 窄下来：上限跟着可用宽度走，助手那侧还要给头像留位
    user.apply_available_width(300)
    assistant.apply_available_width(300)
    assert user.surface.maximumWidth() <= 300
    assert assistant.surface.maximumWidth() <= 300 - 22 - 8
    assert assistant.surface.minimumWidth() <= assistant.surface.maximumWidth()
