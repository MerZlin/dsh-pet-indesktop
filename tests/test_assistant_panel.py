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

from PySide6.QtCore import (  # noqa: E402
    QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt, Signal,
)
from PySide6.QtGui import (  # noqa: E402
    QFontMetrics, QGuiApplication, QPixmap, QRegion,
)
from PySide6.QtTest import QSignalSpy, QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QWidget  # noqa: E402

import shiboken6  # noqa: E402

from pet.agent_exec import confirm as confirm_module  # noqa: E402
from pet.agent_exec import coordinator as coordinator_module  # noqa: E402
from pet import platform_facts  # noqa: E402
from pet.agent_exec import job  # noqa: E402
from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import chrome as asst_chrome  # noqa: E402
from pet.assistant import live_panels  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import settings_rows as asst_rows  # noqa: E402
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
import sys

app = QApplication.instance() or QApplication([])


def _deferred_targets() -> list:
    """当前进程里仍存活的 Qt 对象：应用级子女 + 每个顶层窗口及其整棵 QObject 子树。

    为什么不用 `QApplication.allWidgets()`：每个 widget 要么自己是顶层（无 parent），
    要么挂在某个 top-level 下面，所以从 `topLevelWidgets()` 递归下降已经覆盖全部存活
    widget，并顺带覆盖它们身上的 QObject 子女（model / timer / delegate / action）。
    """
    seen: set = set()
    targets: list = []
    stack = [app]
    stack.extend(QApplication.topLevelWidgets())
    while stack:
        obj = stack.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if not shiboken6.isValid(obj):
            continue      # C++ 侧已销毁的半死对象：连问都不问
        targets.append(obj)
        try:
            stack.extend(obj.children())
        except RuntimeError:
            pass
    return targets


def _pump_deferred() -> None:
    """把 DeferredDelete 排干再 gc —— 逐对象定向派发（照 `tests/conftest.py:377-399`）。

    契约与旧实现一致（排干 `deleteLater()` 投递的删除任务，再 `gc.collect()`），
    只把**派发范围**从"整个进程的排队删除任务"收窄到"当前存活对象图上够得着的那些"。
    进程级 `sendPostedEvents(None, DeferredDelete)` 已被否决：它会把别的测试/别的模块
    排下的删除任务集中引爆在当前用例上，正是全量套件偶发 `0xC0000005`
    (退出码 139) 的机制；实测崩溃栈见
    `.scratch/45-release/fragments/flake-logs/five-5.log`（崩在
    `pet/assistant/panel.py` 的 `QListWidget.clear()` 里）。守卫：
    `tests/test_assistant_pump_scope_guard.py`。

    `processEvents()` 保留：它**不**派发 DeferredDelete（实测：另一枚 deleteLater
    过的 widget 在它之后仍然有效），只推进其余排队事件。
    """
    for _ in range(3):
        app.processEvents()
        for obj in _deferred_targets():
            if not shiboken6.isValid(obj):
                continue
            try:
                QCoreApplication.sendPostedEvents(obj, QEvent.Type.DeferredDelete)
            except RuntimeError:
                pass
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
        # 与 `ChatService` 同面：派发口的滚动摘要调度读 `service.provider`。缺席时那一
        # 旁路只能靠 `AttributeError` 收场（每次派发留一条"摘要调度失败"的假故障）。
        self.provider = object()
        self.sent: list = []
        self.worker = _FakeWorker()
        self._workers = [self.worker]
        self.stopped_calls = 0
        self.detached = False

    # ---- ChatService 的公共面（面板真正用到的这几个） ----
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


def _panel_with_suggestions(tmp_path, **kwargs):
    """给建议行行为用例显式注入完整能力样本。

    默认空态只保留当前配置真正可执行的少量入口；这里要覆盖全部行类型，因此
    在构造期延迟刷新结束后注入 `EMPTY_INTENTS`，测试点击只填不发的公共行为。
    """
    panel, service, cfg = _panel(tmp_path, **kwargs)
    _pump_deferred()
    panel.empty_state.apply_capabilities(intents=asst_cards.EMPTY_INTENTS)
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


def test_the_header_hands_the_workspace_to_more_and_keeps_the_model_in_the_tooltip(tmp_path):
    """A1 改写：顶栏**不再重复工作区**——它搬进「更多 › 位置」那一行（可复制）。

    原文断言：`"工作区" in panel.status_text() and "只读" in panel.status_text()`。
    新断言：顶栏那一行只剩能力事实（写权限关掉时"工具已关闭"这类），工作区/只读档位
    出现在「更多」菜单那一行里；模型名仍在细头的 tooltip 上。
    为什么：A1 把工作区从顶栏撤走（不该在两个地方各说一遍），但事实没有丢——路径变成
    可复制的一行，绝对路径与"为什么待重启"仍在 tooltip 里。
    """
    from pet.assistant import turn as asst_turn

    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_tools", False)
        cfg.set("chat_agent_write_enabled", False)
        cfg.set("chat_agent_exec", False)
        panel.refresh_status()
        header = panel.status_text()
        assert "工作区" not in header, "顶栏不重复工作区"
        assert "模型" not in header, "顶栏不再摆模型名"
        assert "权限" not in header, "顶部的警句式『权限 …』已经撤掉"
        assert "工具已关闭" in header, "顶栏仍要说清『能力被关掉了』这件事"
        assert header == panel.status_label.text()
        # 工作区那一份事实搬到了「更多」里：只读档位如实写，路径行不编假路径
        assert "只读" in panel.workspace_fact_text(), panel.workspace_fact_text()
        assert panel.workspace_path_text() == ""
        assert asst_turn.workspace_line(cfg) in panel.workspace_fact_text()
        assert cfg.chat_settings().active_config.model in panel.status_label.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_header_follows_permission_changes(tmp_path):
    """顶部只有事实：写能力关掉才出现「只读」；权限入口在顶栏，不在 tooltip。

    A1 改写：原文在 `panel.status_text()`（顶栏那一行）里读「只读」。顶栏现在不再重复
    工作区，所以「只读（不可写）」这条事实跟着工作区进了「更多 › 位置」那一行——
    读的地方换成 `workspace_fact_text()`。模型名在 tooltip 里，权限细节不在。
    """
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_exec", True)
        panel.refresh_status()
        assert "只读" not in panel.workspace_fact_text()
        # 视觉第二版：细头不再常驻「命令需确认」chip，改用一行悬停说明
        assert not panel.chip_visible()
        # 权限信息不再出现在 tooltip（它是独立入口），只有模型名
        tooltip = panel.status_label.toolTip()
        assert "确认框" not in tooltip and "免确认" not in tooltip, tooltip

        cfg.set("chat_agent_write_enabled", False)
        panel.refresh_status()
        assert "只读" in panel.workspace_fact_text()

        cfg.set("chat_agent_exec", False)
        panel.refresh_status()
        assert not panel.chip_visible()
        tooltip = panel.status_label.toolTip()
        # 执行关掉后，权限说明不再挂在 tooltip 上
        assert "确认框" not in tooltip and "免确认" not in tooltip, tooltip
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


def test_trust_badge_shows_free_execution_when_authorized(tmp_path):
    """顶栏权限钮常显，文字与 Harness 的三档真实配置一致。"""
    panel, _, cfg = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        cfg.set("assistant_harness_engine", "pipe")
        panel.refresh_status()
        badge = panel.exec_trust_badge
        assert badge.isVisible()
        assert badge.text() == "工作区内"
        assert badge.property("wide") is False

        cfg.set("assistant_harness_exec_tier", "host-auto")
        cfg.set("assistant_harness_approval", "allow")
        assert cfg.save() is True
        panel.refresh_status()
        assert badge.text() == "完全开放"
        assert badge.property("wide") is True

        cfg.set("assistant_harness_exec_tier", "read-only")
        cfg.set("assistant_harness_approval", "ask")
        assert cfg.save() is True
        panel.refresh_status()
        assert badge.text() == "只读"
        assert badge.property("wide") is False

        cfg.set("assistant_harness_exec_tier", "workspace")
        assert cfg.save() is True
        panel.refresh_status()
        assert badge.text() == "工作区内"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_trust_badge_opens_mode_menu(tmp_path):
    """徽章点击后打开权限选择器（mode_menu），不是设置页。

    徽章是权限入口，点击弹出本地模式选择菜单。
    """
    panel, _, cfg = _panel(tmp_path)
    try:
        panel.refresh_status()
        badge = panel.exec_trust_badge
        assert badge is not None
        menu = panel.mode_menu()
        assert menu is not None
        assert not menu.isVisible()
        badge.clicked.emit()
        app.processEvents()
        assert menu.isVisible(), "点击徽章应打开模式菜单"
        # 关闭菜单
        menu.hide()
        app.processEvents()
        assert not menu.isVisible()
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
        _note_generation_done(panel)
        service.finished.emit(rid, "整理好了")
        app.processEvents()

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(panel.session.session_id, asst_session.character_id())
        assert session is not None
        assert [m.content for m in session.messages] == ["帮我整理", "整理好了"]
        _settle_delivery(panel)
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
        # 状态行只报短状态，完整原因在消息格的技术详情与 tooltip 里，不在底部重复
        assert "timed out" in panel.state_label.toolTip()
        # 短原因由运行态行展示；原始报错在默认展开的详情里一字不改。
        bubble = _last_bubble(panel)
        assert "超时" in bubble.runtime_text.text(), "运行态写的是那句人话结论"
        assert bubble.detail_text() == "网络连接失败：timed out"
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
        bubble = _last_bubble(panel)
        assert "没做完" in bubble.runtime_text.text()
        assert "未完成" not in bubble.steps_text(), "运行态已有停止结论，不再重复补步骤"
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

        labels = _session_labels(panel)
        assert len(labels) == 1
        assert all("角色的对话" not in text for text in labels)
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 关闭收口
def test_close_while_busy_defers_destruction_until_the_worker_ends(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        service.worker.running = True

        panel.close()
        _pump_deferred()
        assert shiboken6.isValid(panel), "在飞回合未退出就销毁会把 QThread 一起炸掉"
        assert panel.isHidden() and service.stopped_calls == 0, "K6B2：busy 关窗只隐藏，不停止"

        service.finished.emit(rid, "回答")
        service.worker.running = False
        service.worker.finished.emit()
        assert _pump_until(lambda: not shiboken6.isValid(panel), 10.0), (
            "写盘屏障与 worker 都收口后应完成销毁")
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
    from pet.assistant.k32_ui import K32RecoveredPanel

    inst = _make_instance(tmp_path)
    try:
        inst.open_assistant()
        panel = inst.assistant_panel
        assert isinstance(panel, K32RecoveredPanel)
        assert shiboken6.isValid(panel)
        assert panel.objectName() == "assistant-window"
        sid = panel.current_session_id()
        assert sid.startswith("session:") and sid == panel.controller._session_id
    finally:
        panel = getattr(inst, "assistant_panel", None)
        if panel is not None and shiboken6.isValid(panel):
            panel.close()
        _pump_deferred()


def test_opening_both_chat_and_assistant_keeps_sessions_and_memory_apart(tmp_path):
    from pet.assistant import harness_session, harness_sessions
    from pet.assistant.namespace import ASSISTANT_NAMESPACE
    from pet.chat import memory_binding

    inst = _make_instance(tmp_path)
    try:
        inst.open_modern_chat()
        inst.open_assistant()
        chat = inst.modern_chat_window
        assistant = inst.assistant_panel
        assert chat is not assistant
        assert chat.session.character_id == "shenshen"
        # K32 会话是 Harness 会话（harness_root store + 导航索引），角色会话留在
        # SessionStore 的角色子目录；两条存储路径互不包含。
        assistant_sid = assistant.current_session_id()
        assert assistant_sid.startswith("session:")
        assert chat.session.session_id != assistant_sid
        chat_session_dir = chat.store.root / chat.session.character_id
        harness_store = harness_session.harness_root(inst.config)
        assert harness_store != chat_session_dir
        assert harness_store not in chat_session_dir.parents
        assert chat_session_dir not in harness_store.parents
        index_path = harness_sessions.index_path(inst.config)
        assert index_path.parent not in (chat_session_dir, chat.store.root)
        # 记忆隔离走助手保留命名空间的 persona_scope（与 harness_context 召回同一口径），
        # 与宠物角色 shenshen 的记忆作用域不同。
        assert asst_session.character_id() == ASSISTANT_NAMESPACE
        assistant_scope = memory_binding.persona_scope(ASSISTANT_NAMESPACE)
        assert assistant_scope
        assert assistant_scope != memory_binding.persona_scope(chat.session.character_id)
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
def test_settings_page_is_lazy_and_carries_the_permission_rows(tmp_path):
    """设置页**首次打开才建内容控件**（构造期不付这份钱），建好后权限行与对话偏好都在。

    A1 改写：断言落在 `settings_drawer` 与 `_page_built["settings"]` 上。
    新规格：旧引擎参数（轮数、目录）不再作为用户控件，对话人设与关窗偏好保留。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.settings_drawer is None, "内容控件必须是懒建的（构造期不许变重）"
        assert panel._page_built["settings"] is False
        assert panel.settings_page is not None, "页壳在构造期就存在（页序稳定）"
        panel.open_settings()
        assert panel.current_page() == "settings"
        assert panel.settings_drawer is not None
        assert panel._page_built["settings"] is True
        # B3：可改的行是能力总闸 / 写文件确认 / 写入目录 + 两个入口；
        # 人设与关窗偏好归「对话偏好」页，权限档归顶栏。
        # 2026-11-30 设置瘦身第一批：`assistant_harness_engine` 已从页面移除
        # （引擎恒内置、旧引擎只作启动失败自动回退），所以它进了下面那张"不该存在"的清单。
        for key in ("chat_agent_tools",
                    "chat_agent_write_trust_mode", "chat_agent_write_root",
                    "assistant_ai_settings", "chat_agent_exec_status",
                    "assistant_migration_entry"):
            assert key in panel.settings_drawer.rows, key
        for key in ("assistant_harness_engine",
                    "chat_agent_tool_rounds", "chat_agent_fs_roots",
                    "chat_agent_write_enabled", "chat_agent_exec",
                    "chat_agent_exec_trust_mode", "assistant_persona"):
            assert key not in panel.settings_drawer.rows, f"{key} 应已移除"
    finally:
        panel.deleteLater()
        _pump_deferred()


#: 设置页那五块正文：四个一级分类 + 「高级 › 工具管理」这个二级页。
#: 键 → 该页页内容器的 objectName（`settings_rows.settings_scroll()` 起的名）。
#: Qt 的 `QWIDGETSIZE_MAX`（PySide6 没导出这个常量，与 `decision_dock.py` 同一个数）。
_QWIDGETSIZE_MAX = 16777215

_SETTINGS_BODY_SCROLLS = (
    ("models", "ai-settings-page-connections"),
    ("exec", "ai-settings-page-execution"),
    ("memory", "ai-settings-page-memory"),
    ("drawer", "ai-settings-page-drawer"),
    ("skills", "ai-settings-page-capabilities"),
)

#: 设置页要成立的两档窗口（与视觉规格那几条同档）。
_SETTINGS_SCROLL_TIERS = ((940, 680), (1440, 900))


def test_settings_page_scrolls_instead_of_squeezing_its_rows(tmp_path):
    """设置页只有**一层**滚动：滚动条在页里，外层不滚（五块正文 × 940/1440 两档）。

    A1 改写：滚动区从抽屉自己的 `assistant-drawer-scroll` 换成整页的
    `assistant-page-scroll`；"抽屉宽度 ≥360"那一条改成量内容列（`min(960, 可用−48)`）。

    B7c 改写：四页正文各自住一个 `settings_rows.settings_scroll`（「高级」页那个叫
    `ai-settings-page-drawer`），外层 `assistant-page-scroll` 因此**不许**再有滚动范围
    ——一条滚动条只出现在页里，两种状态同时钉住。

    本轮再改一次（外层当时还在滚：900×640 上「高级」页刚切过去量到 247）：根因是
    `QScrollArea` 在正文布局带 height-for-width 时按 **hfw 高**给正文定高，不是按视口高
    ——模型页那一列 hfw 550/564 比视口 535/495 高 ⇒ 外层留 15/69px 可滚（首屏那枚「保存」
    被推出可视区）；开页后还没来得及结算就切页，两块正文在同一拍里都在册、hfw 742 ⇒
    207/247px。所以判据从"某一页量一次"换成五条，一条都不许放宽：

    ⓪ 最狠的那一拍单独钉：开页之后**还没跑过事件循环**就切到「高级」，再只放一拍——未修
       时外层这一拍是 207（940×680）/ 247（900×640）；
    ① 五块正文 × 两档宽度，**换页后第一拍**（只跑一次 `processEvents`，不靠"再等等它会
       自己收回去"）外层 `maximum() == 0`；外层正文高也等于视口高（hfw 定高那件事没回来）；
    ② 外层滚动位置恒为 0（从对话页带着偏移进来不许把这一页摆歪）；
    ③ 恰好**一层**在滚：可见的滚动容器里带竖向范围的只能有当前页那一个——内容超出一屏时
       它必须 > 0，装得下时它为 0；
    ④ 页面没被压扁（不矮于最小高），也没被拉出外层视口。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        from PySide6.QtWidgets import QScrollArea as _QScrollArea

        outer = panel.settings_page.findChild(_QScrollArea, "assistant-page-scroll")
        assert outer is not None
        outer_bar = outer.verticalScrollBar()

        # ⓪ 开页 → 立刻切页 → 只放一拍（面板刚把四块正文摆进来，布局请求还挂着）
        panel.resize(*_SETTINGS_SCROLL_TIERS[0])
        panel.show()
        panel.open_settings()
        host = panel.settings_host
        host.select("drawer")
        app.processEvents()
        assert outer_bar.maximum() == 0, ("开页第一拍外层就滚了", outer_bar.maximum())
        assert outer.widget().height() == outer.viewport().height(), (
            "外层正文比视口高：又在按 height-for-width 定高",
            outer.widget().height(), outer.viewport().height())
        assert outer_bar.value() == 0, "外层带着偏移进页"

        for width, height in _SETTINGS_SCROLL_TIERS:
            panel.resize(width, height)
            app.processEvents()
            available = panel.page_stack.width()
            assert available - 2 * panel.content_axis() == min(960, available - 48)
            for key, name in _SETTINGS_BODY_SCROLLS:
                host.select(key)
                app.processEvents()          # 只有这一拍：不许"等它收回去"
                assert outer_bar.maximum() == 0, (
                    width, key, "外层又套了一层滚动", outer_bar.maximum())
                assert outer.widget().height() == outer.viewport().height(), (
                    width, key, "外层正文比视口高：又在按 height-for-width 定高",
                    outer.widget().height(), outer.viewport().height())
                assert outer_bar.value() == 0, (width, key, "外层带着偏移进页")

                scroll = host.findChild(_QScrollArea, name)
                assert scroll is not None, (width, key, f"这一页没有自己的滚动容器 {name}")
                assert scroll.widgetResizable()
                page = scroll.widget()
                overflows = page.height() > scroll.viewport().height()
                if overflows:
                    assert scroll.verticalScrollBar().maximum() > 0, (
                        width, key, "页比视口高却滚不动",
                        page.height(), scroll.viewport().height())
                # ③ 一层：可见的滚动容器里带竖向范围的**只有**当前页这一个。
                #
                # 2026-11-25 收窄：`agent_pages` 给技能/工具清单加了**限高内滚**
                # （`LIST_MAX_HEIGHT = 420`，理由是 19 个内置技能会把一张卡撑到 927px、
                # 超过 1440×900 下的页视口 755px，那时"卡片随内容长、页面负责滚"就失效）。
                # 那种容器自己带 `maximumHeight`，是有界清单的正常形态，不属于"外层又套了
                # 一层滚动"——本条要防的是**页正文**在外层再滚一遍，所以把它们排除，
                # 而不是把本条删掉。判据：无界（最大高度是 Qt 的 QWIDGETSIZE_MAX）的
                # 可见滚动容器里，带竖向范围的只能有当前页那一个。
                unbounded = [
                    area for area in panel.settings_page.findChildren(_QScrollArea)
                    if area.maximumHeight() >= _QWIDGETSIZE_MAX]
                scrolling = [
                    area for area in unbounded
                    if area.isVisible() and area.verticalScrollBar().maximum() > 0]
                assert scrolling == ([scroll] if overflows else []), (
                    width, key, [area.objectName() for area in scrolling])
                # ④ 没被压扁、也没被拉出外层视口
                assert page.height() >= page.minimumSizeHint().height(), (
                    width, key, "页被压扁", page.height(), page.minimumSizeHint().height())
                box = QRect(scroll.mapTo(outer.viewport(), QPoint(0, 0)), scroll.size())
                assert outer.viewport().rect().contains(box), (
                    width, key, box, outer.viewport().rect())

        tallest = max(row.minimumSizeHint().height() for row in panel.settings_drawer.rows.values())
        assert tallest > 20, "行被压到 20px 以下说明布局仍在硬挤"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_settings_page_toggles_back_on_second_open(tmp_path):
    """同一个入口第二次触发 = 回对话（整页方案下的"收起"）。

    A1 改写：`drawer_page()` 为空串的语义换成 `current_page() == "conversation"`。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        panel.open_settings()
        assert panel.current_page() == "settings"
        panel.open_settings()
        assert panel.current_page() == "conversation"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_task_log_page_switches_and_refreshes(tmp_path):
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "干点活")
        service.finished.emit(rid, "干完了")
        app.processEvents()
        panel.open_task_log()
        assert panel.current_page() == "task_log"
        assert panel.task_log_drawer is not None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a5_the_task_log_page_survives_losing_its_second_row_entry(tmp_path):
    """人设卡里那条任务记录行撤掉之后，任务记录仍只有一条真入口，且它还好用。

    A5 落法第 4 条：撤掉重复导航，但 `task_log_requested` 信号与页面实例**必须保留**
    （面板接线不断、懒建的页实例仍然复用）。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        panel.open_settings()
        app.processEvents()
        drawer = panel.settings_drawer
        assert "chat_agent_timeline" not in drawer.rows
        assert drawer.findChild(object, "assistantTaskLogBtn") is None

        # 信号还在，面板还接着它
        drawer.task_log_requested.emit()
        app.processEvents()
        assert panel.current_page() == "task_log"
        page = panel.task_log_drawer
        assert page is not None, "任务记录页实例必须保留（懒建、复用）"

        panel.back_to_conversation()
        app.processEvents()
        # 侧栏底部那颗「任务记录」是同一条路：同一个入口、同一个实例
        assert panel.sidebar.task_log_button.text() == "任务记录"
        panel.sidebar.task_log_button.click()
        app.processEvents()
        assert panel.current_page() == "task_log"
        assert panel.task_log_drawer is page, "页实例必须复用，不重建"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_failed_settings_write_note_survives_leaving_and_reopening_the_page(tmp_path):
    """写盘失败的那句话在收起→重开这一页之后仍在（B3 改写：即时写入版）。

    原文钉的是"未保存的草稿提示"不在重开时消失。偏好即时之后没有草稿这种状态，同一条
    判据落在**失败说明**上：那一次写入没成功，用户必须还能在页脚看到原因（而不是被一次
    普通重画抹成"都说好了"）。
    """
    panel, _, cfg = _panel(tmp_path)
    try:
        panel.open_settings()
        drawer = panel.settings_drawer
        cfg.save = lambda: False
        drawer.rows["chat_agent_tools"].click()
        assert not drawer.note.isHidden()

        panel.open_settings()                  # 再点一次 = 回对话
        assert panel.current_page() == "conversation"
        panel.open_settings()                  # 重开（面板在这里 refresh）
        assert panel.current_page() == "settings"
        assert not drawer.note.isHidden(), "重开这一页后仍要看得见失败原因"
        assert cfg.get("chat_agent_tools") is True, "失败要退回原值（磁盘没写）"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_task_log_has_no_second_timeline_surface(tmp_path):
    panel, _, _ = _panel(tmp_path)
    try:
        assert not hasattr(panel, "open_agent_timeline")
        panel.open_settings()
        panel.settings_drawer.task_log_requested.emit()
        assert panel.current_page() == "task_log"
        assert panel.task_log_drawer is not None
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


def test_an_immediate_write_refreshes_the_header(tmp_path):
    """B3 改写：写一次就刷一次细头（原用例是"点『保存』之后刷"）。

    「允许写文件」那一枚开关已经从用户面移除（§2.5 #21），原来的读法（关掉它 → 细头写
    "只读"）也就没有了。判据换成同一件事的两半：① 一次真写入之后面板**真的**走了
    `refresh_status`（`settings_saved → _on_settings_saved` 那根线）；② 写进去的值就在
    盘上（不是只改了内存）。
    """
    panel, _, _cfg = _panel(tmp_path)
    try:
        panel.open_settings()
        panel.settings_host.select("drawer")
        app.processEvents()
        refreshes: list[int] = []
        original = panel.refresh_status

        def _counting_refresh(*args, **kwargs):
            refreshes.append(1)
            return original(*args, **kwargs)

        panel.refresh_status = _counting_refresh
        panel.settings_drawer.rows["chat_agent_write_root"].setText(str(tmp_path / "ws"))
        panel.settings_drawer._save_write_root()
        app.processEvents()
        assert refreshes, "一次即时写入之后面板没有刷新细头"
        assert Config(base=tmp_path).get("chat_agent_write_root").endswith("ws")
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------- 4.5.0 UX 返工（视觉结构）
def test_empty_state_is_an_impression_workbench_home(tmp_path):
    """空态是明确的任务起点：小印记 + 标题 + 真实入口与键盘提示。"""
    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.empty_state_visible()
        empty = panel.empty_state
        assert 72 <= empty.sigil.width() <= asst_cards.EMPTY_SIGIL_WIDTH
        assert 48 <= empty.sigil.height() <= asst_cards.EMPTY_SIGIL_HEIGHT
        assert empty.sigil.clock() is panel.thought_clock
        assert empty.title.text() == "要我做点什么？"
        assert empty.title.font().pixelSize() >= 26
        assert empty.hint.text().strip(), "空态要有一行说明，不能只有标题"
        assert empty.hint.font().pixelSize() >= 15
        assert empty.hint.isHidden()
        assert "Shift+Enter" in panel.input.toolTip()
        assert empty.sigil.width() >= 72
        assert not hasattr(empty, "kicker"), "kicker 已删"
        assert len(panel.suggestion_texts()) >= 2, "空态必须提供少量真实工作入口"
        assert len(empty.suggestions) >= 2
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_injected_suggestion_row_keeps_its_light_contract(tmp_path):
    """建议行组件本身还在（模型没连上时那一行就是它）：形状契约不因撤阵而放松。

    为什么还留着这条：`SuggestionRow` 没有随建议阵一起下线——「先连上一个模型」用的
    就是它，所以它自己的外观契约（行身份 / 可点 / 图标 / 尾部带杆箭头）照样要钉住。
    """
    panel, _, _ = _panel_with_suggestions(tmp_path)
    try:
        empty = panel.empty_state
        assert empty.suggestions, "注入之后应该有行"
        for row in empty.suggestions:
            assert row.objectName() == "assistant-suggestion-row"
            assert row.isEnabled()
            assert row.title().strip() and row.detail().strip()
            assert row.icon_block.pixmap() is not None
            # 2026-11-21 静态视觉批：每条都写一遍「试试」是同一个词重复四遍（像模板），
            # 尾部改成**一枚 12px 带杆箭头**（QPainter 画的，不是字符）。
            assert not hasattr(row, "try_label"), "「试试」标签已撤"
            chevron = row.findChild(asst_chrome.Chevron)
            assert chevron is not None and chevron.is_stem(), "尾部该是一枚带杆箭头"
            assert chevron.width() <= 14, chevron.width()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_suggestion_row_fills_the_input_without_sending(tmp_path):
    """点建议只填入输入框（不自动发送）——发送与否是用户的决定。"""
    panel, service, _ = _panel_with_suggestions(tmp_path)
    try:
        assert service.sent == []
        panel.empty_state.suggestions[0].click()
        app.processEvents()
        assert panel.input_text() == asst_cards.EMPTY_INTENTS[0][0]
        assert service.sent == [], "点建议不许替用户把消息发出去"
        assert panel.send_enabled(), "填进来之后发送键该是活的"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_suggestion_row_answers_a_real_mouse_click(tmp_path):
    """真实鼠标点在**文字上**也要落到那一行（子控件不接鼠标）。

    这一条防的是"点击热区只有行内空白"：标签如果吃了鼠标事件，用户点在标题上就
    什么都不会发生，而 `.click()` 用例是看不出来的。
    """
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtTest import QTest

    panel, service, _ = _panel_with_suggestions(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        row = panel.empty_state.suggestions[1]
        target = row.title_label.geometry().center()
        QTest.mouseClick(row, _Qt.MouseButton.LeftButton, pos=target)
        app.processEvents()
        assert panel.input_text() == asst_cards.EMPTY_INTENTS[1][0]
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


def test_single_line_composer_uses_the_document_layout_baseline(monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtWidgets import QPlainTextEdit

    from pet.assistant import composer_sizing

    editor = QPlainTextEdit()
    editor.setFont(theme.sans_font(20))
    editor.setPlainText("已粘贴内容 · 点击展开")
    editor.resize(400, 40)
    input_widget = SimpleNamespace(
        viewport=editor.viewport,
        font=editor.font,
        document=editor.document,
        fontMetrics=lambda: SimpleNamespace(lineSpacing=lambda: 19),
        display_text=lambda: editor.toPlainText(),
    )
    monkeypatch.setattr(composer_sizing, "_text_height", lambda _input: 20.0)
    monkeypatch.setattr(composer_sizing, "_measure_text_height", lambda *args: 20.0)
    assert composer_sizing.desired_height(None, input_widget) == theme.COMPOSER_HEIGHT


def test_user_bubble_is_right_aligned_and_the_assistant_stays_left(tmp_path):
    """2026-11-01 结构回接（用例改名）：用户右对齐、助手左对齐；上限 760 / 720。

    被改写的旧断言：A3 的 `user.alignment() == "left"`（"同列里的浅底左引文"）。
    新断言：`user.alignment() == "right"`——用户那句话贴着内容轴右缘，助手那句仍贴
    左缘，一右一左读出"谁在说"。宽度上限没有回退到 500/600：仍由内容列推导
    （用户 640 / 助手与内容列同宽 760），见 `test_a3_the_role_caps_follow_the_content_column`。
    助手那侧的身份仍是桌宠缩略图头像，用户这侧没有头像。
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
        assert user.width_cap() == asst_cards.USER_MAX_WIDTH == 960
        assert assistant.width_cap() == asst_cards.ASSISTANT_MAX_WIDTH == 960
        # 实际能占多宽 = min(角色上限, 消息区可用宽度)，任何时刻都不许超过角色上限
        assert user.surface.maximumWidth() <= asst_cards.USER_MAX_WIDTH
        assert assistant.surface.maximumWidth() <= asst_cards.ASSISTANT_MAX_WIDTH
        # 助手回合头保留桌宠头像与肥鱼身份；用户这侧不重复角色名或头像。
        assert assistant.avatar is not None
        assert assistant.avatar.objectName() == "assistant-pet-avatar"
        assert assistant.avatar.width() == asst_cards.theme.AVATAR_MESSAGE
        assert assistant.role_label.text() == "肥鱼"
        assert user.avatar is None and user.role_label is None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_steps_are_a_lightweight_list_not_one_gray_block(tmp_path):
    """工具进度是「圆点 + 一行字」的步骤条，最多 4 行（出厂紧凑档），失败行带语义标记。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "读一下")
        for index in range(12):
            service.activity.emit(rid, "status", f"第 {index} 步")
        app.processEvents()
        bubble = _last_bubble(panel)
        lines = bubble.steps.lines()
        assert len(lines) == asst_cards.DEFAULT_STEP_LINES
        assert lines[-1] == "第 11 步"
        assert lines[0] == f"第 {12 - asst_cards.DEFAULT_STEP_LINES} 步"
        assert len(bubble.steps._rows) == asst_cards.DEFAULT_STEP_LINES
        # 每条都是独立的一行控件（不是一整块文字）
        assert bubble.steps._rows[0].objectName() == "assistant-step-row"

        service.error.emit(rid, "403 拒绝：没有权限")
        app.processEvents()
        last = bubble.steps._rows[-1]
        assert last.property("kind") != asst_cards.STEP_RUNNING
        assert "凭据或权限" in bubble.runtime_text.text()
        assert "凭据或权限" not in bubble.steps_text(), "不追加一条重复失败步骤"
        assert bubble.detail_text() == "403 拒绝：没有权限"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_header_and_pages_keep_their_names_for_visual_contract(tmp_path):
    """视觉契约的 objectName 与尺寸令牌（QSS 按这些名字走，测试也跟着钉住）。

    2026-11-01 结构回接改写：侧栏回来了，`assistant-new-session` 回到侧栏里，设置与
    任务记录是侧栏底部两颗 `assistant-rail-settings` / `assistant-rail-tasklog`，主区是
    `assistant-pages` 栈（没有历史页）。2026-11-10 R2-Final 起是 **4 页**：多出来的
    那一页是「旧数据迁移」（`assistant-page-migration`），入口在设置页高级一层。
    当前外壳使用 62px 页头、无边框窗、940×680 / 最小 860×580、32px 发送键。
    """
    from PySide6.QtCore import Qt as _Qt

    panel, _, _ = _panel(tmp_path)
    try:
        assert panel.objectName() == "assistant-window"
        assert panel.header.height() == 62
        assert panel.windowFlags() & _Qt.WindowType.FramelessWindowHint
        assert panel.size().width() == 940 and panel.size().height() == 680
        assert panel.minimumSize().width() == 860 and panel.minimumSize().height() == 580
        assert panel.new_session_button.objectName() == "assistant-new-session"
        assert panel.new_session_button.parent() is not panel.header, "入口在侧栏里"
        assert panel.sidebar.objectName() == "assistant-rail"
        assert panel.page_stack.objectName() == "assistant-pages"
        assert panel.page_stack.count() == 4
        assert panel.sessions_heading.text() == "会话"
        assert panel.send_button.objectName() == "assistant-send"
        # 设计侧本轮把输入区的附件/发送/停止键统一为 32×32（原 36×36）。
        assert panel.send_button.size().width() == 32
        assert panel.send_button.text() == "", "发送键是矢量箭头，不是字符"
        assert not panel.send_button.icon().isNull()
        assert panel.input.placeholderText() == "交给肥鱼做点什么？"
        assert "Enter" in panel.input.toolTip() and "Shift" in panel.input.toolTip()
        assert not hasattr(panel, "composer_tick"), "输入区不再有竖线标"
        # 品牌是**桌宠缩略图**（不再是字印），住在侧栏顶上
        assert panel.sidebar.brand_mark.width() == 44
        assert panel.sidebar.brand_mark.height() == 44
        assert panel.sidebar.wordmark.text() == "肥鱼"
        assert panel.sidebar.brand_mark.objectName() == "assistant-pet-avatar"
        assert not hasattr(panel, "brand_subtitle")
        assert not hasattr(panel, "kicker")
        # 设置与任务记录是侧栏底部两颗入口（不再藏进菜单）
        assert panel.sidebar.settings_button.text() == "设置"
        assert panel.sidebar.task_log_button.text() == "任务记录"
        # 整页接管：设置页占满**主区**（侧栏不动），主区宽度一位不变
        main_width = panel.main_frame.width()
        panel.open_settings()
        assert panel.page_stack.currentWidget() is panel.settings_page
        assert panel.main_frame.width() == main_width
        assert panel.rail_visible() is True, "设置页保留品牌栏；会话列表按需展开"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_composer_grows_with_multiline_input_within_a_hard_cap(tmp_path):
    """输入区随内容自然增高，但不会吞掉整个消息区。"""
    from pet.assistant import theme

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        initial = panel.composer.height()
        assert initial == theme.COMPOSER_HEIGHT
        panel.set_input_text("\n".join(f"第 {index} 行" for index in range(8)))
        app.processEvents()
        assert panel.composer.height() > initial
        assert panel.composer.height() <= theme.COMPOSER_MAX_HEIGHT
        # 没有手打换行的长段文字，也会按自动换行后的视觉高度撑高。
        panel.set_input_text("这是一段很长的任务描述，" * 80)
        app.processEvents()
        assert panel.composer.height() > initial
        assert panel.composer.height() <= theme.COMPOSER_MAX_HEIGHT
        panel.set_input_text("")
        app.processEvents()
        assert panel.composer.height() == theme.COMPOSER_HEIGHT
    finally:
        panel.close()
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


def test_busy_turn_shows_stop_and_keeps_the_send_as_the_steering_entry(tmp_path):
    """K6A：忙时输入与发送键**仍然可用**（按下发送 = 插一句话进这一轮），停止键同时保留。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        app.processEvents()
        assert not panel.stop_button.isHidden()
        assert panel.send_enabled() is False, "空输入时发送键仍然是禁用的"
        assert panel.input_enabled() is True, "忙时输入框不再禁用（那是插话入口）"
        panel.set_input_text("插一句")
        app.processEvents()
        assert panel.send_enabled() is True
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
    assert assistant.surface.maximumWidth() + asst_cards.conversation_visual.turn_anchor_allowance(assistant) == ASSISTANT_MAX_WIDTH
    assert BUBBLE_MIN_WIDTH <= user.surface.minimumWidth() <= USER_MAX_WIDTH

    # 窄下来：两格都跟随可用宽度；头像已在回合头内部，不再另扣一栏。
    user.apply_available_width(300)
    assistant.apply_available_width(300)
    assert user.surface.maximumWidth() <= 300
    assert assistant.surface.maximumWidth() <= 300
    assert assistant.surface.minimumWidth() <= assistant.surface.maximumWidth()


# ------------------------------------------- 视觉第二版：无边框窗 / 侧轨让位 / 令牌
def test_window_drag_zone_is_the_header(tmp_path):
    """拖动区只剩主区细头：按住左键交给窗口系统的原生移动。

    无边框窗没有系统标题栏，拖动只能自己接。这里钉的是**接线**（按下去会发起移动），
    真正的移动由 `QWindow.startSystemMove` 完成，不在测试里假装搬窗口。
    A1 改写：旧侧轨（品牌块）那一块拖动区随侧栏一起撤掉了，只剩细头。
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
        assert zones == [panel.header], zones
        assert not hasattr(panel, "rail"), "侧轨已经不在了"

        QTest.mousePress(panel.header, _Qt.MouseButton.LeftButton, pos=QPoint(320, 32))
        app.processEvents()
        assert len(calls) == 1, "按住细头要发起窗口移动"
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


def test_pages_take_the_main_area_without_resizing_it(tmp_path):
    """整页接管主区：窗口尺寸、主区宽度都不因换页而变；返回之后对话页原样回来。

    设置与对话共用 96px 品牌栏，会话库按需展开。进设置页、返回对话、再次进入都
    不改变窗口尺寸、主区宽度或品牌栏可见性；同一颗设置入口再点一次返回对话。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.rail_visible() is True, "对话页上会话栏在"
        window_size = panel.size()
        main_before = panel.main_frame.width()
        panel.open_settings()
        app.processEvents()
        assert panel.current_page() == "settings"
        assert panel.size() == window_size, "整页接管不许改窗口尺寸"
        assert panel.main_frame.width() == main_before
        assert panel.main_frame.width() >= 360
        assert panel.rail_visible() is True, "设置页保留品牌栏"
        assert panel.sidebar.isVisible()

        panel.back_to_conversation()
        app.processEvents()
        assert panel.current_page() == "conversation"
        assert panel.main_frame.width() == main_before, "回到对话页主区必须原样退回"
        assert panel.rail_visible() is True, "离开设置页会话栏必须回来"
        assert panel.size() == window_size

        # 再点一次「设置」（同一个入口）也能回去
        panel.open_settings()
        app.processEvents()
        assert panel.current_page() == "settings"
        assert panel.rail_visible() is True
        panel.open_settings()
        app.processEvents()
        assert panel.current_page() == "conversation"
        assert panel.rail_visible() is True
        assert panel.size() == window_size
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_page_back_button_is_reachable_on_every_page(tmp_path):
    """整页方案下唯一的出口是「返回对话」——每张辅助页都有，而且点得动。

    A1 改写：原文读「收起」按钮与遮罩（`drawer_close` / `scrim`）。辅助页现在**不许**
    再建第二个关闭控件（窗口 −/× 只在外壳顶栏），所以断言换成"每页恰好一个返回按钮、
    没有关闭语义的按钮、点了就回对话"。

    2026-11-01 结构回接：只剩两张辅助页（历史页撤掉，会话列表在常驻侧栏里）。
    """
    from PySide6.QtWidgets import QPushButton as _QPushButton

    panel, _, _ = _panel(tmp_path)
    try:
        for opener, name in ((panel.open_task_log, "task_log"),
                             (panel.open_settings, "settings")):
            opener()
            app.processEvents()
            assert panel.current_page() == name
            page = panel.page_stack.currentWidget()
            backs = [button for button in page.findChildren(_QPushButton)
                     if button.objectName() == "assistant-page-back"]
            assert len(backs) == 1, (name, len(backs))
            assert backs[0].text() == "返回对话"
            backs[0].click()
            app.processEvents()
            assert panel.current_page() == "conversation"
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


def test_palette_is_icon_native_grey_blue(tmp_path):
    """v4 女仆蓝白：品牌主蓝 + 冷纸底（`.ui-craft/tokens.md` 目标规格），不用泛 AI 亮蓝。"""
    from pet.assistant import theme

    assert theme.PRIMARY == "#315F9F"
    assert theme.PRIMARY_DEEP == "#274D84"
    assert theme.PRIMARY_SOFT == "#E8EDF2"
    assert theme.INK == "#293247"
    assert theme.INK_MUTED == "#64635F"
    assert theme.FAIL == "#A33D43"
    assert theme.CANVAS == "#F3F0EA" and theme.SURFACE == "#FBFAF7"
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


def _dot_alpha(panel, kind) -> dict:
    """状态标记在几个相对坐标上的 alpha（0-255）：形状是**像素事实**，不是口头约定。

    用 `render(..., DrawChildren)` 而不是 `grab()`：后者会连窗口底色一起画上（四个探针
    全是 255），什么都测不出来。
    """
    dot = panel.status_dot
    dot.set_kind(kind)
    canvas = QPixmap(dot.size())
    canvas.fill(Qt.GlobalColor.transparent)
    dot.render(canvas, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    image = canvas.toImage()
    side = image.width() - 1
    probes = {
        "center": (0.5, 0.5),
        "corner": (0.06, 0.06),
        "top": (0.5, 0.10),
        "left": (0.25, 0.5),
    }
    return {name: image.pixelColor(int(x * side), int(y * side)).alpha()
            for name, (x, y) in probes.items()}


def test_the_status_marker_has_four_different_shapes(tmp_path):
    """D3.3 第 5 条：四态**四种形状**，不再四态共用一个圆点。

    形状判据用四个探针点的 alpha 说话（实心 / 环 / 叉 / 方杠四组读数两两不同）：

    - 完成（`idle`）：实心点 —— 中点、上缘、左缘都实；
    - 进行中（`busy`）：空心环 —— 中点透明、上缘实；
    - 失败（`failed`）：叉 —— 中点实（两笔交汇），上缘与左缘都空；
    - 已停下（`stopped`）：方杠 —— 中点与左缘实，上缘空。
    """
    panel, _service, _ = _panel(tmp_path)
    try:
        idle = _dot_alpha(panel, "idle")
        busy = _dot_alpha(panel, "busy")
        failed = _dot_alpha(panel, "failed")
        stopped = _dot_alpha(panel, "stopped")
        assert idle["center"] > 200 and idle["top"] > 200 and idle["left"] > 200, idle
        assert busy["center"] < 40 and busy["top"] > 200, f"进行中必须是个环：{busy}"
        assert failed["center"] > 200 and failed["top"] < 40 and failed["left"] < 40, (
            f"失败必须是个叉，不是实心点：{failed}")
        assert stopped["center"] > 200 and stopped["top"] < 40 and stopped["left"] > 200, (
            f"停下必须是一道方杠：{stopped}")
        shapes = {
            tuple(sorted(name for name, value in probe.items() if value > 200))
            for probe in (idle, busy, failed, stopped)
        }
        assert len(shapes) == 4, f"四态必须有四种形状，实测 {shapes}"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_failed_bar_retry_is_a_real_button_and_really_resends(tmp_path):
    """D3.3 第 2 条：底栏写着「上一轮失败 · 可重试」，那就必须真的点得动。

    旧行为：这句话是一枚只读 `QLabel`，真正的重试键藏在消息中间的动作行里，用户注意力
    却落在底栏（`d33-ui-review.md` 第二节 2）。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "把下载文件夹归档")
        service.error.emit(rid, "模型服务说额度不够")
        app.processEvents()

        assert panel.state_text() == "上一轮失败 · 可重试"
        action = panel.state_action
        assert action.isVisibleTo(panel) is True, "失败态底栏必须有一枚真的按钮"
        assert action.text() == "重试"
        assert action.accessibleName() == "重试", "读屏要能念出来"
        assert action.toolTip(), "空 tooltip 等于没有说明"

        before = len(service.sent)
        action.click()
        app.processEvents()
        assert len(service.sent) == before + 1, "点下去必须真的重发上一句"
        assert service.sent[-1][0][-1]["content"] == "把下载文件夹归档"
        assert panel.state_text() == "正在处理…", "重发之后这一行跟着回到进行中"
        assert action.isHidden() is True, "进行中不给重试入口（重试本身会拒绝忙）"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_stopped_state_offers_the_same_retry_entry(tmp_path):
    """D3.3 第 3 条：停下也是一个终态，也要给「再试一次」。

    卡片自己只在失败态显示重试（`cards._sync_action_row`），所以停下来的那一轮过去**没有
    任何**重试入口。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑一遍全量测试")
        service.stopped.emit(rid)
        app.processEvents()

        assert panel.state_text().startswith("已停下"), panel.state_text()
        action = panel.state_action
        assert action.isVisibleTo(panel) is True, "停态同样要有重试入口"
        assert action.text() == "重试这一轮", "停态说的是'再跑一遍刚停的那一轮'"
        assert action.accessibleName() == "重试这一轮"

        before = len(service.sent)
        action.click()
        app.processEvents()
        assert len(service.sent) == before + 1
        assert service.sent[-1][0][-1]["content"] == "跑一遍全量测试"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_finished_turn_leaves_no_retry_button_behind(tmp_path):
    """成功轮不摆一枚"再来一次"：那一行不出现按钮。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "做件事")
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert panel.state_action.isHidden() is True
        assert panel.state_action.text() == ""
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_session_title_in_the_header_follows_the_conversation(tmp_path):
    """细头那一行写的是**用户给会话起的名字**：空会话空着 → 没起过名也空着 → 起了名才写。

    2026-11-11 D3.3 第 6 条改写（评审第三节 6）：旧行为是"空态空着 → 有消息就写首条用户
    消息 → 换会话跟着换"，细头于是把用户第一句话按宽度截成一句残句，与下面那条气泡逐字
    重复。新规则只写自定义标题：**没起过名就整行留空**，"我在哪条会话里"由常驻侧栏的
    高亮回答。所以这里断言的三个态是：空会话 / 有消息但没起名 / 起过名。

    A1：细头标题**允许省略一行**（长标题不许挤掉关闭按钮），所以真值断言读
    `header_title()`；能放下时显示文本仍逐字相等。

    P0（ops5.5 UI 评审）：空会话标题要**有名字**，不是泛化的「工作台」
    （`docs/ASSISTANT-UI-DESIGN-2026-10-26.md` §4.1）。第二轮复审 P2-10 把那个名字
    从「新对话」改成「未开始」；第三轮复审又说「未开始」读起来像项目管理状态 ⇒ 空会话
    **索性不写名字**：标题文字写空、它左边那条品牌竖线收起，细头只剩「肥鱼助手」。

    第三轮复审必修 #1：标题位本身仍然可见（`panel.py` 靠它吃掉细头的多余宽度，隐藏它
    会把那份 stretch 摊到右边几个入口之间）。所以这里断言的是"文字为空"，不是"控件
    隐藏"——旧写法断言的正是那个回归。

    2026-11-01 结构回接：品牌（图标 + wordmark）搬回侧栏顶，细头里那条"品牌｜会话名"
    的竖线随之消失（两段文字不再相邻，也就不需要断开它们的那一笔）。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.header_title() == "", "空会话没有名字可写"
        assert panel.title_label.text() == "", "空态标题位只写空，不摆状态名"
        assert panel.title_label.isVisible(), "标题位本身仍在（它吃着细头的余宽）"
        assert panel.sidebar.wordmark.isVisible() is True, "品牌那一句在侧栏顶上"
        assert panel.sidebar.wordmark.text() == "肥鱼"
        rid = _send(panel, service, "把下载里的截图归档")
        service.finished.emit(rid, "好了")
        app.processEvents()
        assert panel.header_title() == "", "没起过名的会话不再复述用户首句"
        assert panel.title_label.text() == ""
        assert panel.title_label.text() != "把下载里的截图归档", "细头与气泡不许说同一句话"

        # 用户真的给它起了名字，细头才写——这才是"当前会话名"
        assert panel.rename_session(panel.current_session_id(), "下载归档") is True
        panel._sync_header_title()
        app.processEvents()
        assert panel.header_title() == "下载归档"

        panel.new_session()
        app.processEvents()
        assert panel.header_title() == ""
        assert panel.title_label.text() == ""
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_the_empty_header_title_does_not_repeat_the_new_session_button(tmp_path):
    """复审 P2-10 起：空态的细头不许长出「第二个名字」。

    两者是**不同的东西**（一个是"现在这段还没开始"的状态，一个是"开一段新的"的动作），
    文案就不许撞字。第三轮复审把那个状态名整个撤掉（「未开始」读起来像项目管理状态）：
    空会话的细头只剩「肥鱼助手」，标题文字写空、品牌竖线收起，于是也不存在与按钮撞字的
    可能——这一条钉的就是"空态没有第二个名字"。收起的是竖线不是标题位（同一条必修 #1）。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.new_session_button.text() == "新对话", "按钮自己那一句不许动"
        assert panel.title_label.text() == panel.header_title()
        assert panel.title_label.text() != panel.new_session_button.text(), (
            f"标题与按钮同字相邻：{panel.title_label.text()!r}")
        assert panel.title_label.text() == ""
        assert panel.sidebar.wordmark.text() == "肥鱼"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_the_header_widgets_do_not_move_when_the_title_appears(tmp_path):
    """第三轮复审必修 #1（结构回接后改写）：细头右侧那几格在空会话与有标题时必须停在同一处。

    回归是"空会话不写名字"那条修法自己造的：`chrome.fit_header_title` 把 `title_label`
    **整个隐藏**，而 `panel.py` 用 `row.addWidget(self.title_label, 1)` 让标题吃掉多余
    宽度——标题一收起，那份 stretch 就被分摊到它右边的几格之间，于是它们整体漂位。
    实测（A1 那版，940 档）空会话 400/539/677、有标题 609/680/738，最远差 209px。

    2026-11-01 结构回接：那三个入口搬进侧栏，细头右边只剩**工作区按钮 / 能力事实 /
    态标 / 免确认徽标**。判据原样保留：标题有字没字，右边这几格的 x 一位都不许动
    （细头里最先被推的正是工作区那一格）。

    2026-11-11 D3.3：细头只在**用户给会话起过名字**时才有字（见 `header_title`），所以
    "标题出现"这一步改成真的改一次名——判据本身一字未改。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        entries = (panel.workspace_button, panel.status_label)
        for width, height in ((940, 680), (860, 580)):
            panel.resize(width, height)
            panel.show()
            app.processEvents()
            assert panel.header_title() == "", "空会话没有名字可写"
            empty = [widget.geometry().x() for widget in entries]
            empty_title_width = panel.title_label.width()
            rid = _send(panel, service, "把下载里的截图归档")
            service.finished.emit(rid, "好了")
            app.processEvents()
            assert panel.rename_session(panel.current_session_id(), "下载归档") is True
            panel._sync_header_title()
            app.processEvents()
            assert panel.header_title() == "下载归档"
            titled = [widget.geometry().x() for widget in entries]
            drift = [abs(a - b) for a, b in zip(empty, titled)]
            assert max(drift) <= 1, (width, empty, titled, drift)
            assert panel.title_label.width() == empty_title_width, (
                width, "标题位宽度不许因为「有字」而变")
            panel.new_session()
            app.processEvents()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_suggestion_row_has_a_visible_hover_state(tmp_path):
    """悬停时整行出现浅色底（自持属性，可机器验，不只靠手感）。"""
    from PySide6.QtCore import QEvent

    panel, _, cfg = _panel_with_suggestions(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        row = panel.empty_state.suggestions[1]
        origin = row.mapTo(panel, row.rect().topLeft())

        def background() -> str:
            image = panel.grab().toImage()
            return image.pixelColor(
                origin.x() + 4, origin.y() + row.height() // 2).name()

        base = background()
        app.sendEvent(row, QEvent(QEvent.Type.Enter))
        app.processEvents()
        assert row.is_hovered() is True
        assert row.property("hovered") is True
        assert background() != base, "悬停要能看出来（浅色底）"

        app.sendEvent(row, QEvent(QEvent.Type.Leave))
        app.processEvents()
        assert row.is_hovered() is False
        assert background() == base
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------- P0 复审：抽屉覆盖层 / 步骤 / 失败态
def test_a_page_never_squeezes_the_main_area_and_is_not_an_overlay(tmp_path):
    """辅助页不压窄主区一半：主区吃满外壳（侧栏那一列让给设置），且辅助页**不是**浮层。

    A1 改写：原文钉的是"覆盖层语义"——侧轨恒在、抽屉 400/380、遮罩盖住主区。整页接管
    之后这些话都不再成立（抽屉、遮罩、DRAWER_INSET 全部撤掉），留在原地的两条判据是
    "主区不被压窄"与"辅助页住在栈里、不是浮在主区上的子控件"。

    设置页与对话共用 96px 品牌栏，主区宽度不随换页改变；设置正文列按
    `min(720, 宿主可用宽)` 居中，不被拉成过宽的管理台。
    """
    from pet.assistant import theme

    panel, _, _ = _panel(tmp_path)
    try:
        for width, height in ((940, 680), (860, 580)):
            panel.resize(width, height)
            panel.show()
            app.processEvents()
            main_before = panel.main_frame.width()
            panel.open_settings()
            app.processEvents()
            assert panel.current_page() == "settings"
            page = panel.page_stack.currentWidget()
            assert page.width() == panel.page_stack.width()
            assert page.height() == panel.page_stack.height()
            assert page.parent() is panel.page_stack, "辅助页在栈里，不是浮在主区上的子控件"
            assert not hasattr(panel, "drawer") and not hasattr(panel, "scrim")
            # 主区 = 外壳 − 96px 品牌栏；设置页切换不改变这段宽度。
            shell = (panel.width() - theme.SHELL_MARGIN * 2 - theme.WINDOW_FRAME * 2
                     - panel.sidebar.width())
            assert panel.main_frame.width() == shell, (width, panel.main_frame.width(), shell)
            assert panel.main_frame.width() == main_before
            assert panel.rail_visible() is True, (width, "设置页保留品牌栏")
            # 内容列封顶 720，同时不被宿主压窄。
            host = panel.settings_host
            content = host._content_column.width()
            assert content == min(720, host.width()), (width, content, host.width())
            floor = 690 if width == 940 else 600
            assert content >= floor, (width, content)
            panel.back_to_conversation()
            app.processEvents()
            assert panel.main_frame.width() == main_before
            assert panel.rail_visible() is True
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_aux_pages_are_left_by_escape_and_return_button_only(tmp_path):
    """Esc 与「返回对话」是辅助页的两条出口；没有遮罩、没有第二个关闭控件。

    A1 改写：遮罩（`scrim`）随整页接管一起撤掉——整页不需要"点外面收起"这件事。
    """
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtTest import QTest

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert not hasattr(panel, "scrim"), "整页接管不需要遮罩"

        panel.open_settings()
        app.processEvents()
        assert panel.current_page() == "settings"
        QTest.keyClick(panel, _Qt.Key.Key_Escape)
        app.processEvents()
        assert panel.current_page() == "conversation"

        panel.open_task_log()
        app.processEvents()
        assert panel.current_page() == "task_log"
        QTest.keyClick(panel, _Qt.Key.Key_Escape)
        app.processEvents()
        assert panel.current_page() == "conversation"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_steps_merge_one_row_per_step_and_collapse_after_the_turn(tmp_path, monkeypatch):
    """步骤时间线：**一步只占一行**，状态原地推进，整轮结束后折叠（复审 P0-1）。

    播报层对同一个动作会先发"正在查看目录：x"再发"看完目录 x"；这两条必须合成一行，
    否则界面上同一步会并列两行（复审截图里 x≈310–480 那两行）。

    脉冲那两条断言前面把平台判据钉成"允许动画"：offscreen 平台恒返回"减少动画"，
    表本来就不许转（见 `tests/test_assistant_motion.py`），在这里读到的 False 是
    平台的答案而不是折叠逻辑的答案。
    """
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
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
        # H0-F10：详情默认折叠（摘要常显），脉冲只在**看得见**的行上走；用户展开之后
        # 才需要那个"还在跑"的动效。
        assert "进行中" in bubble.steps.summary_text(), bubble.steps.summary_text()
        bubble.steps.toggle.click()
        app.processEvents()
        assert bubble.steps.pulse_active(), "进行中要有脉冲（和未开始区分）"
        rows = bubble.steps._rows
        assert [row.property("kind") for row in rows][-1] == asst_cards.STEP_RUNNING
        # 看完了就把用户那次展开收回去：这一步是"用户自己的表态"，终态不许改它。
        bubble.steps.toggle.click()
        app.processEvents()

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


def test_failed_turn_uses_a_compact_action_row_and_collapses_raw_error(tmp_path):
    """失败使用简短结论，原始错误默认折叠且可通过详情展开。"""
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑一下测试")
        long_reason = ("provider 返回 429：当前额度不足（请求 id 2f7c9a…）；"
                       "已重试 2 次，最后一次在 12:41:07 放弃。")
        service.error.emit(rid, long_reason)
        app.processEvents()
        bubble = _last_bubble(panel)
        # 失败先显示简短原因，原始错误按需展开。
        assert bubble.state() == "failed"
        assert bubble.runtime_symbol.state() == "failed", (
            "失败是自绘图形（不是字体里的 ✕）")
        assert "额度" in bubble.runtime_text.text()
        assert not bubble._retry_short.isHidden() and not bubble.runtime_row.isHidden()
        assert bubble.retry_button is bubble._retry_short, "失败态只能有一个重试控件"
        assert bubble.conclusion_label.isHidden(), "短原因只由运行态行展示一次"
        assert not bubble.action_row.isHidden(), "失败也保留固定高度动作槽"
        assert bubble.copy_button.graphicsEffect().opacity() == 0
        assert "没有" not in bubble.conclusion(), "「没改动文件」是独立一行，不再塞进结论"
        assert bubble.file_fact_label.isHidden()
        assert bubble.detail_text() == long_reason
        assert bubble.details_expanded() is False
        assert bubble.detail_label.isHidden()
        assert not bubble.detail_toggle.isHidden()
        bubble.detail_toggle.click()
        assert bubble.details_expanded() is True
        assert bubble.detail_label.text() == long_reason
        # 28px 失败动作行承载重试；复制仍仅 hover 时出现。
        assert not bubble._retry_short.isHidden()
        assert bubble._retry_short.height() == asst_cards.ACTION_ROW_HEIGHT
        assert bubble.copy_button.graphicsEffect().opacity() == 0
        bubble.set_hovered(True)
        assert not bubble.copy_button.isHidden()
        assert bubble.copy_button.text() == "复制"
        # 底部状态行是短句 + 可重试
        assert panel.state_text() == "上一轮失败 · 可重试"
        # 复制结论与原始错误。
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
        assert len(empty.suggestions) >= 2, "空态提供少量真实工作入口"
        assert empty.findChild(QWidget, "assistant-intent-card") is None
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_body_text_uses_960_px_cap_and_readable_secondary_ink(tmp_path):
    """正文与内容列同宽 760；头像归回合头，用户气泡对比度门槛不放松。"""
    from pet.assistant import theme

    assert asst_cards.ASSISTANT_MAX_WIDTH == theme.CONTENT_COLUMN_MAX == 960
    assert theme.contrast_ratio(theme.INK_MUTED, theme.CANVAS) >= 4.5
    assert theme.contrast_ratio(theme.INK_MUTED, theme.SURFACE) >= 4.5
    assert theme.contrast_ratio(theme.INK, theme.CANVAS) >= 7.0
    # 用户引文是浅底 + 正文墨色（不再是深主色 + 白字）
    assert theme.contrast_ratio(theme.INK, theme.PRIMARY_SOFT) >= 7.0
    assert theme.BODY_PX >= 12 and theme.AUX_PX == theme.MIN_TEXT_PX == 13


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
    """品牌与回合头复用应用图标；空态使用共享生成图形，与宿主帧无关。"""
    from pet.application_icon import load_application_icon

    assert not load_application_icon().isNull(), "测试环境应能读到 assets/icon.ico"
    cfg = Config(base=tmp_path)
    service = _FakeService()
    panel = asst_panel.AssistantPanel(cfg, service=service)
    try:
        assert not panel.windowIcon().isNull(), "窗口图标也要用软件图标"
        assert panel.sidebar.brand_mark.has_pixmap(), "侧栏品牌要用软件图标"
        assert panel.empty_state.sigil.clock() is panel.thought_clock
        rid = _send(panel, service, "看看下载")
        service.finished.emit(rid, "看完了")
        app.processEvents()
        bubble = panel._bubbles[-1]
        assert bubble.avatar is not None and bubble.avatar.has_pixmap()
        for avatar in (panel.sidebar.brand_mark, bubble.avatar):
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
            assert panel.sidebar.brand_mark.has_pixmap() is False
            assert not panel.empty_state.sigil.grab().isNull()
            assert panel.sidebar.brand_mark.objectName() == "assistant-pet-avatar"
            assert not panel.sidebar.brand_mark.grab().isNull()
        finally:
            panel.deleteLater()
            _pump_deferred()
    finally:
        chrome._ICON_CACHE.clear()


def test_suggestions_are_one_vertical_list_at_both_widths(tmp_path):
    """建议是纵向紧凑行：940 与 860 都不需要折行，也不把窗口最小高度顶上去。"""
    from pet.assistant.cards import SUGGESTION_ROW_HEIGHT

    panel, _, _ = _panel_with_suggestions(tmp_path)
    try:
        for width, height in ((940, 680), (860, 580)):
            panel.resize(width, height)
            panel.show()
            app.processEvents()
            empty = panel.empty_state
            assert len(empty.suggestions) == len(asst_cards.EMPTY_INTENTS)
            for row in empty.suggestions:
                assert row.height() >= SUGGESTION_ROW_HEIGHT
                assert row.height() == row.heightForWidth(row.maximumWidth())
            assert panel.size().height() == height, "空态不许把窗口最小高度顶上去"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_connection_probe_result_uses_semantic_color_tokens(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    from PySide6.QtGui import QColor, QPalette

    from pet.assistant import settings_visual

    template = Path(settings_visual.__file__).with_suffix(".qss").read_text(encoding="utf-8")

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/v1/models"
            self.respond(200, b'{"data":[{"id":"test-model"}]}')

        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.server.reject_inference:
                self.respond(404, b"{}")
            else:
                self.respond(200, b'{"choices":[{"message":{},"finish_reason":"stop"}]}')

        def respond(self, code, body):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        panel, _, _ = _panel(tmp_path)
        from tests.test_assistant_model_list import CatalogConnection

        panel._config_link = lambda: CatalogConnection({})
        try:
            panel.show()
            panel.open_settings()
            window = panel.settings_host.ai_window()
            assert window.wait_for_idle()
            window.protocol_combo.setCurrentIndex(window.protocol_combo.findData("openai_chat"))
            window.base_url_edit.setText(f"http://127.0.0.1:{server.server_port}/v1")
            from tests.test_assistant_ai_window_entry import add_model

            add_model(window, "test-model")
            window.api_key_edit.setText("test-key")
            # B4：状态行说的是 `probe_copy` 那一句（kind → 人话的唯一出处），三种 kind
            # 各自的语气（ok / fail / warn）与颜色令牌不变。
            from pet.assistant import probe_copy

            for inference, reject, tone, token, text in (
                (True, False, "ok", "INLINE_SUCCESS", probe_copy.text_for("model_ok")),
                (True, True, "fail", "INLINE_FAILURE", probe_copy.text_for("model_unavailable", code="404")),
                (False, False, "warn", "INLINE_WARNING", probe_copy.text_for("list_only")),
            ):
                server.reject_inference = reject
                window.inference_probe_check.setChecked(inference)
                window.test_button.click()
                assert not window.test_button.isEnabled()
                assert _pump_until(window.test_button.isEnabled, budget=12), window.status.text()
                assert f'QLabel#ai-settings-status[tone="{tone}"] {{\n    color: __{token}__;' in template
                assert window.status.isVisible()
                assert window.status.text() == text
                assert window.status.property("tone") == tone
                color = window.status.palette().color(QPalette.ColorRole.WindowText)
                assert color == QColor(theme.TOKENS[token])
        finally:
            server.shutdown()
            worker.join()
            panel.deleteLater()
            _pump_deferred()


def test_settings_save_feedback_is_in_the_page_header_and_the_footer_stays_put(tmp_path):
    """保存回执在正文顶上那一行；动作页脚（待写密钥标记 +「保存密钥」）钉在滚动区下面。

    2026-11-26：回执行不再是**面板页头**——页头归 `panel._build_aux_page` 那一份共享
    实现（标题 + 忙时那一行 + 返回对话），三张辅助页同一套。函名里的 `page_header` 是
    旧结构留下的名字（改名要动 e2e 基线，本批不动），判据已按新结构写：回执在
    `assistant-settings-header` 那一行、页面页头是 `assistant-page-header`。

    B7b 改写（原名 `..._and_actions_scroll_with_content`）：那一句写的正是被修掉的
    行为——页脚原来是页面里的最后一块，跟着正文一起滚，模型一多就滚出了可视区
    （用户原话「现在还没法保存」）。现在判据是反过来的：它**不在**滚动区里、
    在滚动区下沿之下，且整条滚动区内占位的行一个都没少。

    页头对齐那一条（2026-11-21 修）：原来断言页头右缘 == 内容列右缘，实测 920 vs 896
    ——B7a 把宿主内距改成 0 之后，页头那一行还写着 `SETTINGS_PAGE_PAD`、本身又是整个
    右列的宽，于是它比内容列**内容**的右缘多出一个页边距。现在页头与页走同一份横向轴
    （`settings_rows.axis_margins`：封顶 `CONTENT_WIDTH` + `axis_side()`），判据因此写成
    逐像素 `==`：页头的左右缘 == 内容列各让出 `axis_side()` == 当前页组面的左右缘。

    B7c 再修一次（原文把 `axis_side()` 的输入写成**内容列外框宽**）：四页正文现在都住在
    页内滚动区里，视口比外框窄一条常驻滚动槽位（720 → 712），组面右缘因此内缩 8px，
    而按外框算的页头还在 872——四页里有两页差 8。判据从"外框 − 2×axis_side"换成
    "视口 − 2×axis_side"，页头与组面仍然逐像素相等，只是基准改成了页真正拿到的那一宽。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(1440, 900)
        panel.show()
        panel.open_settings()
        host = panel.settings_host
        window = host.ai_window()
        scroll = panel.settings_page.findChild(QScrollArea, "assistant-page-scroll")
        assert panel.settings_page.findChild(QWidget, "assistant-page-footer") is None
        model_scroll = window.model_scroll
        # 2026-11-25：模型页没有保存按钮；页脚里那一枚是「保存密钥」，只在有密钥待写时出现。
        assert window.save_key_button.isHidden(), "空密钥时页面上不该有「保存」字样"
        assert window.model_footer.isAncestorOf(window.save_key_button)
        assert window.model_footer.isHidden()
        window.api_key_edit.setText("sk-footer-pinned-only")
        app.processEvents()
        assert window.model_footer.isVisible()
        assert window.model_footer.mapTo(panel, QPoint()).y() >= (
            model_scroll.mapTo(panel, QPoint()).y() + model_scroll.height() - 1), (
            "页脚没有钉在滚动区下沿")
        assert not model_scroll.isAncestorOf(window.save_key_button), "页脚又被放回滚动区里了"
        assert window.save_key_button.isVisible()
        window.api_key_edit.clear()
        app.processEvents()

        host._buttons["exec"].click()
        app.processEvents()
        notice = host.save_notice
        timer = notice.expiry
        expired = QSignalSpy(timer.timeout)
        assert notice.text() == "" and not timer.isActive()
        window.web_search._web_search_enabled.click()
        app.processEvents()
        assert notice.isVisible() and notice.text() == "已保存"
        back = panel._aux_chrome[asst_panel.PAGE_SETTINGS]["back"]
        header = notice.parentWidget()
        # 内容块（封顶 720 的那一列）本身：B7d 起它外面多了一层"可用区域"容器，
        # 居中位移住在那层的内距里，所以这里不能再取正文布局的第一项。
        content = host._content_column
        # 2026-11-26：回执行与「返回对话」不再同属一个页头——页头归面板（标题 + 返回），
        # 回执留在正文顶上那一行。这里只钉"谁在哪一层"，位置关系由下面那组轴判据管。
        assert header.objectName() == "assistant-settings-header"
        assert back.parentWidget().objectName() == "assistant-page-header"
        # 页头与正文是**同一份横向轴**：这一页的视口宽各让出 `axis_side()` 就是组面的
        # 左右缘，页头必须逐像素落在同一条线上（左边是标题，右边是回执与页头动作）。
        page = window.execution_page
        viewport_width = page.parentWidget().width()
        groups = [group for group in page.groups if group.isVisible()]
        assert groups, "当前页一个组面都没有，无法判页头对齐"
        band_left = min(group.mapTo(host, QPoint(0, 0)).x() for group in groups)
        band_right = max(group.mapTo(host, QPoint(group.width(), 0)).x() for group in groups)
        side = asst_rows.axis_side(viewport_width)
        assert content.mapTo(host, QPoint(0, 0)).x() + side == band_left
        assert content.mapTo(host, QPoint(0, 0)).x() + viewport_width - side == band_right
        assert host.header.width() == viewport_width, (
            host.header.width(), viewport_width)
        assert header.mapTo(host, QPoint(0, 0)).x() == band_left, (
            header.mapTo(host, QPoint(0, 0)).x(), band_left)
        assert header.mapTo(host, QPoint(header.width(), 0)).x() == band_right, (
            header.mapTo(host, QPoint(header.width(), 0)).x(), band_right)
        assert notice.geometry().right() <= header.width()
        assert notice.mapTo(host, QPoint(0, notice.height())).y() <= scroll.mapTo(host, QPoint()).y()
        assert timer.isActive() and timer.isSingleShot() and timer.interval() == 1200
        assert expired.wait(4000)
        assert notice.text() == "" and not timer.isActive()

        host._buttons["drawer"].click()
        app.processEvents()
        drawer = panel.settings_drawer
        # B3：页脚操作条（保存/撤销）整条删除（规格 §2.6 #34）——回执只剩页头那枚
        # `SaveNotice`，"这条回执跟着页面一起走"的判据因此落在它身上。
        assert not hasattr(drawer, "actions_bar")
        assert not hasattr(drawer, "save_btn")
        assert not hasattr(drawer, "revert_btn")
        assert scroll.widget().isAncestorOf(drawer)

        panel.open_task_log()
        app.processEvents()
        assert not notice.isVisible()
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

    A4：`_segments()` 每段多了第三位（围栏语言，文本段恒为空串），解包跟着改；
    断言的**内容**一个字没动。
    """
    segments = bubble._segments()
    widgets = bubble._body_widgets
    assert len(widgets) == len(segments), (
        [type(widget).__name__ for widget in widgets], segments)
    for widget, (kind, body, _lang) in zip(widgets, segments):
        if kind == "code":
            assert isinstance(widget, asst_cards.CodeBlock), (
                type(widget).__name__, segments)
            assert widget.code() == "\n".join(body.splitlines()).rstrip(), (widget.code(), body)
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


def test_suggestion_titles_are_not_eaten_by_the_arrow_at_860(tmp_path):
    """860 档建议标题完整可读，不被箭头吃掉。"""
    panel, _, _ = _panel_with_suggestions(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        app.processEvents()
        row = panel.empty_state.suggestions[0]
        full = row.title()
        assert full == asst_cards.EMPTY_INTENTS[0][0]
        needed = row.title_label.fontMetrics().horizontalAdvance(full)
        assert row.title_label.width() >= needed, (row.title_label.width(), needed)
        assert row.title_label.text() == full, row.title_label.text()
        for other in panel.empty_state.suggestions:
            assert other.title_label.text() == other.title()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_the_composer_line_has_three_states_and_never_changes_width(tmp_path):
    """输入卡只有一条线，三态：常态发丝线 → hover 加深 → 聚焦主色；粗细恒 1px。

    上游 Kimi Code 与 Antigravity 的输入框都是这一形态（"会呼吸的线"）：卡本身无阴影，
    状态全由线的颜色说，几何一个像素都不动——所以这里同时钉住"宽度不变"。
    """
    from PySide6.QtCore import QEvent

    from pet.assistant import theme

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        composer = panel.composer
        assert bool(composer.property("hovered")) is False
        width, height = composer.width(), composer.height()

        app.sendEvent(composer, QEvent(QEvent.Type.Enter))
        app.processEvents()
        assert bool(composer.property("hovered")) is True
        app.sendEvent(composer, QEvent(QEvent.Type.Leave))
        app.processEvents()
        assert bool(composer.property("hovered")) is False
        assert (composer.width(), composer.height()) == (width, height), (
            "hover 不许改几何：线只换颜色")

        sheet = panel.styleSheet()
        hover_box = sheet.split('QFrame#assistant-composer[hovered="true"]', 1)[1][:120]
        assert "border: 1px solid " + theme.LINE_STRONG in hover_box, hover_box
        # 三态都不许出现 2px：一进一出会让整张卡长胖、里面的字跟着跳。
        for state in ("focused", "dropActive", "hovered"):
            rule = sheet.split(f'QFrame#assistant-composer[{state}="true"]', 1)[1][:120]
            # 注意这里判 `2px solid`，不是 `2px`：后面紧跟的注释里有「32px 圆键」
            # 这种字样，按 `2px` 判会误伤。
            assert "border: 1px solid" in rule and "2px solid" not in rule, rule
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_composer_focus_is_visible_and_suggestions_have_their_own_focus_ring(tmp_path):
    """输入框聚焦有 2px 主蓝描边；建议行键盘焦点也是 2px 描边。"""
    from PySide6.QtCore import QEvent

    from pet.assistant import theme

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        # 打开即把焦点放到输入区（不是侧栏第一个按钮）
        assert panel.composer_focused() is True
        app.sendEvent(panel.input, QEvent(QEvent.Type.FocusOut))
        app.processEvents()
        assert panel.composer_focused() is False
        app.sendEvent(panel.input, QEvent(QEvent.Type.FocusIn))
        app.processEvents()
        assert panel.composer.property("focused") is True

        sheet = panel.styleSheet()
        assert 'QFrame#assistant-composer[focused="true"]' in sheet
        # 2026-11-22（设计 §3）：聚焦与拖放的描边**恒为 1px**——改前是 2px，焦点进出会让
        # 整条输入卡长胖 1px、里面的字跟着跳。状态由颜色与底色表达，几何不动。
        focus_box = sheet.split('QFrame#assistant-composer[focused="true"]', 1)[1][:120]
        assert "border: 1px solid " + theme.PRIMARY in focus_box, focus_box
        drop_box = sheet.split('QFrame#assistant-composer[dropActive="true"]', 1)[1][:120]
        assert "border: 1px solid " + theme.PRIMARY in drop_box, drop_box
        assert "QPushButton#assistant-suggestion-row:focus" in sheet
        focus_rule = sheet.split("QPushButton#assistant-suggestion-row:focus", 1)[1][:120]
        assert "2px solid" in focus_rule
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_retired_engine_parameters_are_not_controls_and_survive_unrelated_saves(tmp_path):
    """轮数/额外目录不再是用户设置，但存量值不被无关偏好保存重置。"""
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("chat_agent_tool_rounds", 16)
        cfg.set("chat_agent_fs_roots", "D:/keep-reading")
        assert cfg.save() is True
        panel.open_settings()
        app.processEvents()
        drawer = panel.settings_drawer
        assert "chat_agent_tool_rounds" not in drawer.rows
        assert "chat_agent_fs_roots" not in drawer.rows
        assert not hasattr(drawer, "_rounds")
        assert not hasattr(drawer, "_fs_roots")

        # B3 改写：没有「保存」按钮了，改动一次即时写入；两个引擎参数照样不被碰
        drawer.rows["chat_agent_tools"].click()
        drawer.rows["chat_agent_tools"].click()
        reloaded = Config(base=tmp_path)
        reloaded.reload()
        assert reloaded.get("chat_agent_tool_rounds") == 16
        assert reloaded.get("chat_agent_fs_roots") == "D:/keep-reading"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_running_turn_shows_the_stop_button_next_to_the_send_button(tmp_path):
    """运行态：红色描边的圆形停止键出现，发送键**原位保留**（K6A：它是插话入口）。

    D3.3 第 4 条（评审第二节 4）：这枚键过去只有一个红环方块图标，没有文字也没有提示，
    用户找不到"怎么停"。它的 tooltip 与可访问名从此是**契约**：读屏念「停止」，鼠标停上去
    读「停止这一轮」。断言在这里，改文案时会被叫住。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "长任务")
        app.processEvents()
        assert not panel.send_button.isHidden(), "忙时发送键不许消失（插话入口）"
        assert not panel.stop_button.isHidden()
        # 设计侧本轮把输入区的附件/发送/停止键统一为 32×32（原 36×36）。
        assert panel.stop_button.size().width() == 32
        assert "assistant-stop" == panel.stop_button.objectName()
        assert panel.stop_button.toolTip() == "停止这一轮", "悬停必须说清这枚键做什么"
        assert panel.stop_button.accessibleName() == "停止", "读屏必须念得出「停止」"
        service.stopped.emit(rid)
        app.processEvents()
        assert panel.stop_button.isHidden()
        assert not panel.send_button.isHidden()
    finally:
        panel.deleteLater()
        _pump_deferred()


# --------------------------------------------- 第五轮：圆角 / 描边 / 浮层规范
def test_fillet_and_border_scale_is_one_source_of_truth(tmp_path):
    """圆角与描边只有一份刻度（卡片 12 / 对话框 14 / 字段 8；描边只用一族）。

    A1 改写：抽屉（16px 浮层圆角）随整页接管一起消失，`RADIUS_DRAWER` 令牌已删除；
    原来的抽屉规则断言换成"辅助页是一整页——没有圆角、没有阴影、只有一条页头分隔线"。
    """
    from pet.assistant import theme

    assert (theme.RADIUS_CARD,
            theme.RADIUS_DIALOG, theme.RADIUS_FIELD) == (12, 14, 8)
    assert not hasattr(theme, "RADIUS_DRAWER"), "浮层抽屉的圆角令牌已经随抽屉撤掉"
    assert not hasattr(theme, "DRAWER_INSET")
    assert theme.BORDER == "#E8E3DA"
    assert theme.BORDER_SOFT == "#E8E3DA" and theme.BORDER_STRONG == "#D8D0C3"
    # 旧名字统一到同一族（不允许再出现第二种蓝边）
    assert theme.CARD_BORDER == theme.BORDER
    assert theme.CODE_BORDER == theme.BORDER
    assert theme.LINE == theme.BORDER_SOFT

    panel, _, _ = _panel(tmp_path)
    try:
        sheet = panel.styleSheet()
        # 辅助页是主区里的一整页：只有一条页头分隔线，没有圆角 / 没有外侧阴影
        assert "QFrame#assistant-drawer {" not in sheet, "抽屉样式已经撤掉"
        page_rule = sheet.split("QFrame#assistant-page-header {", 1)[1][:160]
        assert "border-bottom: 1px solid %s" % theme.BORDER in page_rule
        assert "border-radius" not in page_rule
        # 抽屉内部的分组瓦片不再套第二层描边
        card_rule = sheet.split("QFrame#assistant-settings-card {", 1)[1][:120]
        assert "border: none" in card_rule
        row_rule = sheet.split("QFrame#assistantTaskLogRow {", 1)[1][:120]
        assert "border: none" in row_rule
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_page_fills_the_whole_main_area_at_both_widths(tmp_path):
    """辅助页占满主区（四边都贴到主区边界），不是一张留呼吸边的浮卡。

    A1 改写：原文钉"抽屉四边各留 10px，且主区宽度还要减掉侧轨"。整页接管之后：
    页 = 主区（0 inset）。2026-11-01 结构回接：侧栏回来了，于是当年的判据是
    "主区 = 窗口 − 透明边距 − 描边 − 侧栏"。

    B7a 裁定再改写（2026-11-21）：设置页收起会话栏，这条判据里**不许再有侧栏那一项**
    ——主区就是整个外壳。宽度档从 940/860 拓宽到 940/1440（小窗被挤与大窗留白两档都要
    真占满），并补一条内容列：940 下 ≥ 700（旧契约里它只有 482）。
    """
    from pet.assistant import theme
    from pet.assistant.settings_visual import CONTENT_WIDTH

    panel, _, _ = _panel(tmp_path)
    try:
        for width, height in ((940, 680), (1440, 900)):
            panel.resize(width, height)
            panel.show()
            panel.open_settings()
            app.processEvents()
            page = panel.page_stack.currentWidget()
            frame = panel.main_frame
            assert page.geometry() == panel.page_stack.rect(), page.geometry()
            assert page.parent() is panel.page_stack
            # 主区宽度 = 窗口 − 外壳透明边距 − 描边 − 96px 品牌栏
            assert frame.width() == (
                panel.width() - theme.SHELL_MARGIN * 2 - theme.WINDOW_FRAME * 2
                - panel.sidebar.width()), (width, frame.width())
            assert panel.rail_visible() is True, (width, "设置页保留品牌栏")
            content = panel.settings_host._content_column.width()
            if width == 940:
                assert content >= 700, (width, content)
            else:
                assert content == CONTENT_WIDTH, (width, content)
            panel.back_to_conversation()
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

_needs_windows = pytest.mark.skipif(
    not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")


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


def test_p1_2_an_external_publish_refreshes_the_badge_without_touching_the_page(tmp_path):
    """外部发布之后权限钮必须跟上，且**不许顺手重画设置页**。

    B3 改写（原文后半句是"刷新状态把偏好草稿吞了"）：偏好即时之后没有草稿可吞，同一条
    "别顺手动用户的页面"落在别的地方——已经写下去的值不许被重画弄丢，页脚的失败说明
    也不许被一次无关发布抹掉。
    """
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "pipe")
        assert cfg.save() is True
        panel.open_settings()
        panel.settings_host.select("drawer")
        app.processEvents()
        drawer = panel.settings_drawer
        drawer.rows["chat_agent_write_root"].setText("D:/写下去就不许动")
        drawer._save_write_root()
        badge = _badge(panel)
        assert badge.text() == "工作区内"

        other = Config(base=tmp_path)
        other.set("assistant_harness_exec_tier", "host-auto")
        other.set("assistant_harness_approval", "allow")
        assert other.save() is True
        cfg.reload()
        assert live_panels.refresh_all() >= 1

        assert badge.text() == "完全开放", "外部发布之后权限钮必须跟上"
        assert drawer.rows["chat_agent_write_root"].text() == "D:/写下去就不许动"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_p1_2b_a_revocation_is_not_blocked_by_an_unsaved_draft(tmp_path):
    """撤权不被无关的人设草稿挡住；权限钮与配置读同一份已提交值。"""
    from pet.settings_slot_config import route_settings_config

    main = Config(base=tmp_path)
    main.set("assistant_harness_exec_tier", "host-auto")
    main.set("assistant_harness_approval", "allow")
    assert main.save() is True

    cfg = route_settings_config(Config(base=tmp_path, instance_id="slot-0"))
    cfg.set("assistant_harness_engine", "pipe")
    panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
    try:
        panel.refresh_status()
        badge = _badge(panel)
        assert panel.current_mode() == "host-auto"
        assert badge.text() == "完全开放"

        cfg.set("assistant_persona", "还没保存的人设")
        assert cfg._pending_main, "用例前提：主配置这一路有未保存草稿"

        other = Config(base=tmp_path)
        other.set("assistant_harness_exec_tier", "workspace")
        other.set("assistant_harness_approval", "ask")
        assert other.save() is True

        cfg.reload()
        assert panel.current_mode() == "workspace", "撤权被未保存草稿挡住了"
        panel.refresh_status()
        assert badge.text() == "工作区内"
        assert cfg.get("assistant_persona") == "还没保存的人设"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------- P1-3 收口：草稿机制删除（B3，规格裁定 #4）
# 原文这一族钉的是"改人设 / 改写入目录 → 收起 → 再打开，草稿不丢"。规格 2026-11-21 §
# 「已裁定」第 4 条把偏好改成**即时写入**，整套草稿机制（`stash_draft` / `take_draft` /
# `_UNSETTLED_DRAFTS` / `FORM_KEYS`）连同页脚「保存/撤销改动」一起删除——"草稿会不会丢"
# 这个问题的前提没了。留下来的判据是同一条"别无声丢用户的输入"，落在新机制上：
# 改一个控件就落盘，所以**任何时刻**都不存在"看起来改了、其实没写"的窗口。


def test_a_settings_change_is_on_disk_before_the_user_leaves_the_page(tmp_path):
    """改一下就走：值已经在盘上，侧栏那颗「设置」也不该再喊"未保存"。"""
    panel, _, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        assert cfg.save() is True
        panel.open_settings()
        panel.settings_host.select("drawer")
        app.processEvents()
        drawer = panel.settings_drawer
        drawer.rows["chat_agent_write_root"].setText(str(tmp_path / "ws"))
        drawer._save_write_root()

        # 还没离开这一页，值就已经在盘上了
        on_disk = Config(base=tmp_path)
        on_disk.reload()
        assert on_disk.get("chat_agent_write_root").endswith("ws")
        assert drawer.is_dirty() is False

        panel.back_to_conversation()
        app.processEvents()
        assert panel.sidebar.settings_button.text() == "设置", (
            "已经写下去的改动不许在侧栏喊「未保存」")

        # 切页往返、关窗重开：读到的都是盘上那一份
        panel.open_settings()
        app.processEvents()
        assert drawer.rows["chat_agent_write_root"].text().endswith("ws")
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 会话管理
# 参照 Kimi Code 的会话列表：行内改名、真删（二次确认、默认取消）、搜索、复制路径。
# 这里钉的是**产品行为**：编辑器从 `session_rename_editor()` 拿、菜单从
# `build_session_menu()` 拿，改名/删除都走公开入口，不戳控件内部实现。


def _hover_list_row(viewport, point) -> None:
    """把鼠标移动**直接投递**给列表视口。

    离屏平台上 `QTest.mouseMove` 走的是全局光标（`QCursor::setPos`），事件会被送到
    "光标下那个窗口"——整文件一起跑时，前面用例留下的窗口会让这条移动落到别处，
    而单跑又一切正常。这里直接 sendEvent 到视口，命中 panel.eventFilter 里同一条
    `_handle_rail_event` 路径，去掉对全局光标与用例顺序的依赖。
    """
    from PySide6.QtGui import QMouseEvent

    app.sendEvent(viewport, QMouseEvent(
        QEvent.Type.MouseMove, QPointF(point), QPointF(viewport.mapToGlobal(point)),
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier))


def _row_of_session(panel, session_id: str) -> int:
    for row in range(panel.session_list.count()):
        item = panel.session_list.item(row)
        if item is not None and item.data(Qt.ItemDataRole.UserRole) == session_id:
            return row
    return -1


def _session_labels(panel) -> list[str]:
    return [
        panel.session_list.item(row).text()
        for row in range(panel.session_list.count())
        if panel.session_list.item(row).data(Qt.ItemDataRole.UserRole)
    ]


def _first_session_row(panel) -> int:
    for row in range(panel.session_list.count()):
        if panel.session_list.item(row).data(Qt.ItemDataRole.UserRole):
            return row
    raise AssertionError("session list has no session rows")


def _session_ids(panel) -> list[str]:
    return [
        str(panel.session_list.item(row).data(Qt.ItemDataRole.UserRole))
        for row in range(panel.session_list.count())
        if panel.session_list.item(row).data(Qt.ItemDataRole.UserRole)
    ]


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


def test_session_delete_confirm_defaults_to_cancel_and_cancel_keeps_the_file(tmp_path):
    """W69-F3：删会话的第一步是**页内确认条**——默认那一边是「不删」，取消不删文件。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("归档", "归档截图")])
        panel.refresh_sessions()

        strip = panel.session_delete_confirm
        assert panel.delete_session(session_id) is False, "摆条那一次什么都不删"
        assert strip.is_open(), "点删除要先摆出页内确认条"
        assert strip.cancel_button.text() == "不删", "默认那一边必须是不删"
        assert strip.focusWidget() is strip.cancel_button, "焦点落在「不删」上"
        assert "归档" in strip.text_label.text(), strip.text_label.text()
        assert "不能恢复" in strip.text_label.text(), strip.text_label.text()

        strip.cancel_button.click()
        assert not strip.is_open()
        assert _row_of_session(panel, session_id) >= 0
        asst_session.store(cfg).flush()
        assert asst_session.has_session_file(cfg, session_id), "取消不能删掉文件"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_session_delete_asks_in_page_and_deletes_only_after_the_in_page_yes(tmp_path):
    """W69-F3：删会话那条路**一次窗口都不开**——页内确认条说"不删"就一个字节不动。

    改前：`_build_delete_dialog` 造一个 `QMessageBox` 并 `exec()`（阻塞整页）。改后：
    侧栏菜单「删除会话」只是把主区那条确认条摆出来；回车/Esc/「不删」都不删文件，
    「删除」才走既有那条真删路径。这条用例走的是**真菜单项**，不直调 `delete_session`。
    """
    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("归档", "归档截图")])
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        strip = panel.session_delete_confirm
        action = _menu_action(panel.build_session_menu(session_id), "删除会话")
        assert action is not None, "会话行菜单里要有「删除会话」"

        action.trigger()
        _pump_deferred()
        assert strip.is_open() and strip.isVisible(), "点删除要先摆出页内确认条"
        assert strip.window() is panel, "确认条必须在同一个窗口里（不许另开窗口）"
        assert QApplication.activeModalWidget() is None, "不许弹模态框"
        assert not panel.page_stack.isAncestorOf(strip), (
            "确认条不能住在某一张页里（换页之后就看不见了）")
        asst_session.store(cfg).flush()
        assert asst_session.has_session_file(cfg, session_id), "还没确认就删 = 老毛病换了个地方"

        # 直接回车 = 不做（默认方向永远是更安全的那一边）
        QTest.keyClick(strip, Qt.Key.Key_Return)
        _pump_deferred()
        assert not strip.is_open()
        asst_session.store(cfg).flush()
        assert asst_session.has_session_file(cfg, session_id), "回车不许删掉文件"
        assert _row_of_session(panel, session_id) >= 0

        action.trigger()
        _pump_deferred()
        assert strip.is_open(), "第二次也要先问（不是只问一次）"
        strip.confirm_button.click()
        _pump_deferred()
        assert _row_of_session(panel, session_id) == -1, "确认之后才真删"
        asst_session.store(cfg).flush()
        assert not asst_session.has_session_file(cfg, session_id)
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
            if panel.session_list.item(row).data(Qt.ItemDataRole.UserRole)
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
        assert panel.session_list.currentRow() == _row_of_session(panel, order[2])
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


def test_history_row_actions_and_title_elision_at_860(tmp_path):
    """侧栏 860 档：行内两个动作按钮的命中框与绘制同源；窄行时标题用省略号收口。

    2026-11-01 结构回接：列表回到常驻侧栏里，860 档侧栏是 200（A1 那版是整页 760），
    所以"长标题一定会被省略"重新变成**真实宽度**上的判据，不再需要拿一个合成的窄
    rect 去验证（`rail_row_actions` / `title_rect` / `elided_title` 的契约没变）。
    """
    from PySide6.QtCore import QRect as _QRect

    panel, _service, cfg = _panel(tmp_path)
    try:
        long_title = "把下载文件夹里的截图按月份归档并生成一份清单备用"
        _seed_sessions(cfg, [(long_title, long_title)])
        panel.resize(860, 580)
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        panel.sessions_button.click()
        _pump_deferred()
        panel.session_list.setCurrentRow(0)
        _pump_deferred()

        delegate = panel.session_list.itemDelegate()
        item = panel.session_list.item(0)
        rect = panel.session_list.visualItemRect(item)
        assert rect.width() > 100 and rect.height() > 10, "行要先被真正排版"
        assert 150 <= rect.width() <= 340, (
            f"860 档会话库行宽 {rect.width()} 超出按需面板的边界")

        kinds = [kind for kind, _r in asst_chrome.rail_row_actions(rect, busy=False)]
        assert kinds == [asst_chrome.ACTION_MENU, asst_chrome.ACTION_DELETE]
        assert panel.session_list.horizontalScrollBar().maximum() == 0, "不许横向溢出"

        # 真实行宽上就要省略号收口（按钮出现时标题让位给它们）
        base_font = panel.session_list.font()
        area = delegate.title_rect(rect, actions_visible=True)
        assert area.width() >= 40, "让位给按钮之后标题仍要放得下几个字"
        shown = delegate.elided_title(
            long_title[:asst_panel.TITLE_CHARS], rect, base_font, actions_visible=True)
        assert shown.endswith("…"), "长标题必须被省略号截断"
        advance = QFontMetrics(delegate.title_font(base_font)).horizontalAdvance(shown)
        assert advance <= area.width() + 1
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_the_rail_hover_row_tracks_the_pointer_while_buttons_stay_visible(tmp_path):
    """悬停行仍然是一处真值（行底高亮读它），但它**不再**决定按钮出不出场。

    W66-B2（2026-11-18 台账 §B ②）：改前这条用例叫
    `test_hover_buttons_only_show_on_the_hovered_or_selected_row`，判的是"移开之后按钮
    要收回去"。按钮现在**常显**（`chrome.rail_actions_shown`），所以那条断言已经不成立；
    悬停行本身仍在（委托用它画浅底），读法不变。常显与可点的判据见
    `test_session_row_actions_are_on_screen_without_hover` /
    `test_a_row_action_click_works_without_hovering_first`。
    """
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息")])
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        # 先打开按需会话库，再量真实列表几何
        panel.open_history()
        panel.sessions_button.click()
        _pump_deferred()
        panel.refresh_sessions()
        _pump_deferred()

        viewport = panel.session_list.viewport()
        assert panel.rail_hover_row() == -1, "鼠标没进来之前没有悬停行"

        rect = panel.session_list.visualItemRect(panel.session_list.item(0))
        _hover_list_row(viewport, rect.center())
        _pump_deferred()
        assert panel.rail_hover_row() == 0
        assert panel.session_list.property(asst_chrome.HOVER_ROW_PROPERTY) == 0, (
            "委托画浅底与命中判定必须读同一处悬停行")

        QTest.mouseMove(viewport, QPoint(rect.center().x(), viewport.height() - 2))
        _pump_deferred()
        assert panel.rail_hover_row() == -1, "移开之后悬停行回到 -1（按钮照旧在屏上）"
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
        # 先打开按需会话库，再量真实列表几何
        panel.open_history()
        panel.sessions_button.click()
        _pump_deferred()
        panel.refresh_sessions()
        _pump_deferred()
        current_before = panel.session_list.currentRow()
        first_row = _first_session_row(panel)
        target = panel.session_list.item(first_row).data(Qt.ItemDataRole.UserRole)
        rect = panel.session_list.visualItemRect(panel.session_list.item(first_row))
        viewport = panel.session_list.viewport()
        delete_box = [
            box for kind, box in asst_chrome.rail_row_actions(rect, busy=False)
            if kind == asst_chrome.ACTION_DELETE
        ][0]

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: True)
        _hover_list_row(viewport, rect.center())
        _pump_deferred()
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=delete_box.center().toPoint())
        _pump_deferred()

        assert _row_of_session(panel, target) == -1, "点了哪一行的删除键就删哪一条"
        assert len(_session_labels(panel)) == 1
        if current_before >= 0:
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
        panel.sessions_button.click()
        _pump_deferred()

        viewport = panel.session_list.viewport()
        rect = panel.session_list.visualItemRect(
            panel.session_list.item(_first_session_row(panel)))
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


def test_b5_a_single_group_keeps_a_lightweight_header(tmp_path):
    """只有一组时也保留轻量组头：侧栏要能一眼看出会话属于哪个工作区/时段。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _set_metas(panel, [("今天的一条", 0), ("今天又一条", 0)])
        rows = _rail_rows(panel)
        assert [kind for kind, _text in rows] == ["group", "session", "session"]
        assert rows[0][1] == "今天"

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
        assert title.pixelSize() == 14 and title.weight() == QFont.Weight.Medium
        assert clock.pixelSize() == 13
    finally:
        delegate.deleteLater()


# --------------------------------------------------------------- B8 空态构图
def test_b8_the_empty_state_hugs_the_content_axis_and_is_centered(tmp_path):
    """空态垂直居中，左边仍与正文和输入区共用内容轴。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        empty = panel.empty_state
        margins = empty.layout().contentsMargins()
        axis = panel.content_axis()
        assert (margins.left(), margins.right()) == (axis, axis), margins
        assert margins.left() == panel.conversation_layout.contentsMargins().left()
        assert margins.left() == panel._bottom_layout.contentsMargins().left()
        holder = empty._holder
        title_x = empty.title.mapTo(empty, QPoint(0, 0)).x()
        # 意识流方向：生成图形是欢迎块第一格，标题在它右侧；应用图标只留在品牌与回合头。
        assert empty.sigil.isVisibleTo(empty), "空态的生成图形建了却藏着"
        assert empty.sigil.clock() is panel.thought_clock
        avatar_x = empty.sigil.mapTo(empty, QPoint(0, 0)).x()
        # 欢迎块整体在内容列里水平居中，块内仍左对齐。
        gap_left = holder.mapTo(empty, QPoint(0, 0)).x() - margins.left()
        gap_right = (empty.width() - margins.right()) - (holder.mapTo(empty, QPoint(0, 0)).x()
                                                         + holder.width())
        assert abs(gap_left - gap_right) <= 2, (gap_left, gap_right)
        assert avatar_x == holder.mapTo(empty, QPoint(0, 0)).x(), (
            avatar_x, holder.mapTo(empty, QPoint(0, 0)).x())
        assert title_x == avatar_x, (title_x, avatar_x)
        top = empty.sigil.mapTo(empty, QPoint(0, 0)).y()
        assert top >= margins.top(), (top, margins.top())
        title_top = empty.title.mapTo(empty, QPoint(0, 0)).y()
        assert top <= title_top, (top, title_top, "图形与标题同一条欢迎行")
        center = holder.mapTo(empty, holder.rect().center()).y()
        assert abs(center - empty.rect().center().y()) <= 24, center
        # 建议列有读宽上限，不把短文案拉成一条横贯全窗的带子
        assert holder.width() <= asst_cards.SUGGESTION_COLUMN_WIDTH
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_b8_suggestions_stay_compact_at_both_widths(tmp_path):
    """940 与 860 都是纵向紧凑建议行，窗口高度不被空态顶大。"""
    panel, _, _ = _panel_with_suggestions(tmp_path)
    try:
        for width, height in ((940, 680), (860, 580)):
            panel.resize(width, height)
            panel.show()
            app.processEvents()
            empty = panel.empty_state
            assert len(empty.suggestions) == len(asst_cards.EMPTY_INTENTS)
            for row in empty.suggestions:
                assert row.height() >= asst_cards.SUGGESTION_ROW_HEIGHT
                assert row.height() == row.heightForWidth(row.maximumWidth())
            assert panel.size().height() == height
            assert empty._holder.width() <= asst_cards.SUGGESTION_COLUMN_WIDTH
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------- 重开旧会话：还原工作单
def test_reopening_a_session_rebuilds_the_steps_and_the_summary(tmp_path):
    """重开旧会话要还原**这一轮做了什么**：步骤行与折叠摘要。

    落盘口径：终态那次保存把步骤行与思考面板的进度行一起写进 `message.activity`
    （见 `activity_lines.records`），思考正文另进 `message.reasoning`；所以重开时
    这些字段确实在。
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
            # 终态折叠成「3 步 ›」，摘要归步骤组件所有。
            assert restored.steps.collapsed()
            assert restored.steps.summary_text() == "3 步 ›"
            assert restored.head is None
            assert restored.steps.isAncestorOf(restored.steps.toggle)
            # 第四版不再有每轮状态签和水线：状态事实由正文与失败块承担。
            assert not hasattr(restored, "waterline")
            assert restored.state_tag is None
            # H0-F10：重开的卡不知道这一轮什么时候开始，所以**不报**总时长
            # （控件在，但没有可声称的事实）。
            assert restored.elapsed_text() == "", restored.elapsed_text()
            assert restored.elapsed_basis() == "observation"
            assert restored.elapsed_label.isHidden() is True
        finally:
            fresh.close()
            fresh.deleteLater()
            _pump_deferred()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_reopening_a_session_restores_the_persisted_thinking_text(tmp_path):
    """重开必须把**已落盘的思考正文**装回思考面板。

    写侧把思考正文放在 `ChatMessage.reasoning`（独立字段，成功/失败/停止三路都写），
    把步骤行与思考面板的进度行放在 `message.activity`。读侧曾经拿
    `activity_lines.split()` 恒为空的第一格去恢复思考面板，于是**每一轮重开都丢掉
    已经写在盘上的思考正文**——而屏幕上看不出少了什么（面板只是空的）。
    """
    reasoning = "我先想了想：先列目录，再写归档清单。"
    progress = "联网查了归档命名规范"
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "把下载文件夹归档")
        service.activity.emit(rid, "reasoning", reasoning)
        service.activity.emit(rid, "status", progress)
        service.activity.emit(rid, "status", "📁 看完目录 下载（42 项）")
        service.finished.emit(rid, "归档完了。")
        _pump_deferred()
        persisted = panel.session.messages[-1]
        assert persisted.reasoning == reasoning, "写侧没把思考正文落进独立字段"
        assert progress in persisted.activity, "思考面板的进度行要在 activity 里"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()

    fresh = _reopen(cfg)
    try:
        restored = fresh._bubbles[-1]
        restored_reasoning, restored_activity = restored.thinking.record
        assert restored_reasoning == reasoning, (
            f"重开丢掉了已落盘的思考正文：{restored_reasoning!r}")
        assert progress in restored_activity, (
            f"重开丢掉了思考面板的进度行：{restored_activity!r}")
        # 步骤行照旧回步骤条（两类行各回各家，互不污染）。
        assert "📁 看完目录" in restored.steps_text()
    finally:
        fresh.close()
        fresh.deleteLater()
        _pump_deferred()


def test_reopening_a_failed_session_restores_the_reason_line(tmp_path):
    """失败的重开：淡红错误块、原因行、步骤都要回来（详情原文一字不改）。"""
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
            assert restored.surface.property("state") == asst_cards.STATE_FAILED
            assert restored.state_tag is None
            assert "额度" in restored.conclusion(), restored.conclusion()
            assert restored.details_text().strip(), "复制详情要有内容"
            assert len(restored.steps.lines()) == len(original.steps.lines())
            # A3 改写：原文 `assert restored.steps.collapsed()`。失败的一轮现在**不收**
            # 步骤（与实时失败轮同一口径：现场要留在屏上），所以重开也不收。
            assert not restored.steps.collapsed(), "失败轮重开时步骤仍要看得见"
        finally:
            fresh.close()
            fresh.deleteLater()
            _pump_deferred()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_reopening_a_session_that_persisted_no_steps_says_nothing_it_cannot_know(tmp_path):
    """没有步骤的旧消息：不编步骤、不编状态装饰（如实为空）。"""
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
        assert bubble.steps.toggle.isHidden()
        # 第四版不靠每轮状态签表达完成：没有步骤就是普通正文。
        assert bubble.state_tag is None
        assert not hasattr(bubble, "waterline")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 滚动跟随（用户实测回归）
def _scrollable_panel(tmp_path, *, bubbles: int = 14):
    """构造一个真的能滚的会话：固定窗口高 + 足够多的长消息。"""
    panel, service, cfg = _panel(tmp_path)
    panel.resize(900, 520)
    panel.show()
    app.processEvents()
    for index in range(bubbles):
        panel._add_bubble("assistant", f"第 {index} 条旧消息。" + "长内容铺开视口。" * 30)
    app.processEvents()
    return panel, service, cfg


def _wait_scrollable(panel) -> None:
    bar = panel.conversation.verticalScrollBar()
    assert _pump_until(lambda: bar.maximum() > 120, budget=2.0), (
        f"会话没能变成可滚动（maximum={bar.maximum()}）")


def test_streaming_delta_does_not_yank_the_viewport_back_down(tmp_path):
    """用户报的 bug：思维链一直在长，滚轮上翻看他上面的消息却做不到。

    流式增量（正文 / 思考过程）**只跟随、不强制**——用户已经上翻时，内容再长
    也不许把他拽回底部。
    """
    panel, service, _ = _scrollable_panel(tmp_path)
    try:
        _wait_scrollable(panel)
        bar = panel.conversation.verticalScrollBar()
        rid = _send(panel, service)
        _pump_deferred()
        # 用户在流式过程中往上翻
        bar.setValue(0)
        app.processEvents()
        assert panel._stick_to_bottom is False, "上翻之后跟随必须停掉"

        panel._on_delta(rid, "正文还在不断输出。" * 40)
        panel._on_activity(rid, "reasoning", "心里嘀咕还在不断输出。" * 40)
        app.processEvents()
        _pump_deferred()

        assert bar.value() == 0, "流式输出把上翻的用户拽回了底部"
        assert panel._stick_to_bottom is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_streaming_keeps_following_while_the_user_stays_at_the_bottom(tmp_path):
    """反过来也要守住：用户贴着底部时，增量必须继续跟到底（不能因修复而变懒）。"""
    panel, service, _ = _scrollable_panel(tmp_path)
    try:
        _wait_scrollable(panel)
        bar = panel.conversation.verticalScrollBar()
        rid = _send(panel, service)
        _pump_deferred()
        bar.setValue(bar.maximum())
        app.processEvents()
        assert panel._stick_to_bottom is True

        before = bar.maximum()
        panel._on_delta(rid, "新正文。" * 200)
        _pump_deferred()
        assert bar.maximum() > before, "内容没长高，这条断言就没有意义"
        assert bar.value() == bar.maximum(), "贴着底部时没有跟到底"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_sending_a_message_still_jumps_to_the_bottom_from_anywhere(tmp_path):
    """`force=True` 的场合不能一起变懒：自己刚发一条消息，理应看到它。"""
    panel, service, _ = _scrollable_panel(tmp_path)
    try:
        _wait_scrollable(panel)
        bar = panel.conversation.verticalScrollBar()
        bar.setValue(0)
        app.processEvents()
        assert panel._stick_to_bottom is False

        _send(panel, service)
        _pump_deferred()
        assert panel._stick_to_bottom is True
        assert bar.value() == bar.maximum(), "发出消息后没有回到最新内容"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_programmatic_scrolling_does_not_count_as_user_intent(tmp_path):
    """程序自己贴底也发 valueChanged：不能被当成"用户想跟随"，否则上翻立刻失效。"""
    panel, service, _ = _scrollable_panel(tmp_path)
    try:
        _wait_scrollable(panel)
        bar = panel.conversation.verticalScrollBar()
        bar.setValue(0)
        app.processEvents()

        # 程序贴底期间，valueChanged 必须被忽略
        panel._scroll_to_bottom()
        app.processEvents()
        assert bar.value() == bar.maximum()
        assert panel._stick_to_bottom is True
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_wheel_scroll_up_detaches_follow_before_the_next_delta(tmp_path):
    """真实滚轮事件（不是 `setValue`）也要能接管滚动——用户报的是滚轮。

    `setValue` 只覆盖"程序改值"这一条；滚轮走的是 QScrollArea 自己的事件路径，
    这里直接投一个 `QWheelEvent` 给视口，证明它与 `setValue` 殊途同归。
    """
    from PySide6.QtGui import QWheelEvent

    panel, service, _ = _scrollable_panel(tmp_path)
    try:
        _wait_scrollable(panel)
        bar = panel.conversation.verticalScrollBar()
        rid = _send(panel, service)
        _pump_deferred()
        assert bar.value() == bar.maximum()

        viewport = panel.conversation.viewport()
        centre = viewport.rect().center()
        event = QWheelEvent(
            QPointF(centre), QPointF(viewport.mapToGlobal(centre)),
            QPoint(0, 0), QPoint(0, 120),      # 向上滚一格
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(viewport, event)
        app.processEvents()
        assert bar.value() < bar.maximum(), "滚轮没把视口移上去"
        assert panel._stick_to_bottom is False, "滚轮上翻之后必须停跟随"

        panel._on_delta(rid, "增量还在继续。" * 60)
        _pump_deferred()
        assert panel._stick_to_bottom is False, "增量把滚轮上翻的意图盖掉了"
        assert bar.value() < bar.maximum()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ K3 任务账本
def test_k3_deleting_a_session_also_removes_its_task_ledger(tmp_path, monkeypatch):
    """会话删了，它的任务账本也必须一起走（与工作记录同一条纪律）。"""
    from pet.assistant import plan as asst_plan
    from pet.assistant import turn as asst_turn
    from pet.chat import agent_tools as at

    panel, _service, cfg = _panel(tmp_path)
    try:
        first, second = _seed_sessions(cfg, [("甲", "甲的账本"), ("乙", "乙的账本")])
        for session_id, text in ((first, "甲的任务"), (second, "乙的任务")):
            session = asst_session.new_session(cfg, provider_id="p", system_prompt="")
            session.session_id = session_id
            plan = asst_turn.prepare_turn(cfg, user_text="列一步", session=session)
            outcome = at.agent_registry(plan.runtime).run(
                asst_plan.TOOL_NAME, {"items": [{"text": text, "status": "pending"}]})
            assert outcome.ok is True
        assert asst_plan.plan_path(cfg, first).exists()
        assert asst_plan.plan_path(cfg, second).exists()

        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: True)
        assert panel.delete_session(first) is True
        _pump_deferred()
        assert not asst_plan.plan_path(cfg, first).exists(), "删会话要连账本一起删"
        assert asst_plan.plan_path(cfg, second).exists(), "别的会话的账本一个字都不许动"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_k3_ledger_update_uses_the_existing_activity_area(tmp_path):
    """账本更新走**现有**活动区：一行真实计数，不新增面板、不把正文塞进 target。"""
    from pet.assistant import plan as asst_plan
    from pet.chat import agent_progress as ap

    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "把这几步做完")
        detail = asst_plan.detail_line([
            {"text": "读 build.py", "status": "done"},
            {"text": "修 add()", "status": "in_progress"},
            {"text": "跑 pytest", "status": "pending"},
        ])
        line = "".join(ap.ProgressNarrator().narrate(
            ap.result_progress(asst_plan.TOOL_NAME, {}, ok=True, detail=detail)))
        assert line
        service.activity.emit(rid, "status", line)
        app.processEvents()
        steps = _last_bubble(panel).steps_text()
        assert "进行中「修 add()」" in steps
        assert "待办 1" in steps and "完成 1" in steps
        # 失败不许画成成功：同一个工具失败时走中性失败行
        failed = "".join(ap.ProgressNarrator().narrate(ap.result_progress(
            asst_plan.TOOL_NAME, {}, ok=False, code=asst_plan.CODE_TOO_MANY)))
        assert "没成功" in failed
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================== B2 终态呈现
# 这一节的判据来自 `R0-TERMINAL-VOCABULARY-2026-10-29.md` §4/§5：面板底部状态行与
# 消息格结论必须是**从回合流水的事实派生**的，而不是"没失败就报完成"。
# 每一条用例都走真实面板 + 真 `TurnJournal`（`_dispatch_turn` 装配的那份），
# 只是把 provider 会写的那几笔事实直接写进流水——面板读到的事实与生产完全同源。
def _note_generation_done(panel):
    """补上"生成侧确实答完了"这一笔（真实 provider 在生成线程 finally 里写它）。

    假 service 不会写，而交付判定（`journal.derive_delivery`）要读它：没有这笔事实的
    一轮**不能**确认做成——它同时也是"交付判定参与最终裁决"那条的外部输入。
    """
    from pet.assistant import turn_journal as journal_mod

    journal = getattr(panel, "_journal", None)
    if journal is not None and not journal.fold().generation_terminal:
        journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)


def _b2_journal(panel):
    """本回合的真实流水（`_dispatch_turn` 装配；没有它时用例自己会红）。"""
    journal = panel._journal
    assert journal is not None, "本回合没有流水：B2 的派生链断了"
    return journal


def _b2_finish(panel, service, rid, text="答完了"):
    _note_generation_done(panel)
    service.finished.emit(rid, text)
    app.processEvents()


def test_b2_exhausted_rounds_never_shows_a_bare_completion(tmp_path):
    """反例 1：轮数耗尽 → 用户可见结论不是「完成」，且带「轮数上限」。"""
    from pet.assistant import turn_journal as journal_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "把这堆文件都读一遍")
        _b2_journal(panel).note_generation_terminal(
            "completed", code=journal_mod.REASON_ROUNDS_EXHAUSTED)
        _b2_finish(panel, service, rid)

        state = panel.state_text()
        assert state != "完成", state
        assert "轮数上限" in state, state
        assert panel.state_label.property("state") == "", "回答仍然给出去了：不是失败态"
        assert "轮数上限" in _last_bubble(panel).conclusion()
        assert panel.input_enabled()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_b2_a_time_limit_and_a_user_stop_are_two_different_sentences(tmp_path):
    """反例 2：时间到与用户按停止不再是同一句话（R0 §4 I-9）。"""
    from pet.assistant import turn_journal as journal_mod

    timed_panel, timed_service, _ = _panel(tmp_path)
    (tmp_path / "b").mkdir(exist_ok=True)
    stopped_panel, stopped_service, _ = _panel(tmp_path / "b")
    try:
        rid = _send(timed_panel, timed_service, "读一个很大的目录")
        journal = _b2_journal(timed_panel)
        journal.note_tool_started("c1", "fs_read")
        journal.note_tool_result("c1", "fs_read", False, code="tool_timeout")
        journal.note_generation_terminal("completed",
                                        code=journal_mod.REASON_TIME_EXHAUSTED)
        _b2_finish(timed_panel, timed_service, rid)

        rid = _send(stopped_panel, stopped_service, "做件长事")
        stopped_service.stopped.emit(rid)
        app.processEvents()

        assert timed_panel.state_text() != stopped_panel.state_text(), (
            f"时间到与用户按停仍是同一句：{timed_panel.state_text()}")
        assert "时间" in timed_panel.state_text()
        assert "停下" in stopped_panel.state_text()
    finally:
        timed_panel.deleteLater()
        stopped_panel.deleteLater()
        _pump_deferred()


def test_b2_a_truncated_reply_is_announced_on_the_card_and_the_state_line(tmp_path):
    """反例 3：有正文但 finish_reason=length → 「输出被截断」，不是完成。"""
    from pet.assistant import turn_journal as journal_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "写一篇长文")
        _b2_journal(panel).note_generation_terminal(
            "completed", code=journal_mod.REASON_OUTPUT_TRUNCATED)
        _b2_finish(panel, service, rid, "这是一段写到一半的")

        assert "截断" in panel.state_text()
        bubble = _last_bubble(panel)
        assert "切断" in bubble.conclusion()
        assert "这是一段写到一半的" in bubble.text(), "半截正文照留，不因为截断就丢掉"
        assert bubble.state() == asst_cards.STATE_DONE
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_b2_a_planner_degrade_is_named_instead_of_completed(tmp_path):
    """反例 4：planner 降级 → 显示降级事实，不是完成。"""
    from pet.assistant import turn_journal as journal_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "先查资料再回答")
        _b2_journal(panel).note_generation_terminal(
            "completed", code=journal_mod.REASON_PLANNER_DEGRADED)
        _b2_finish(panel, service, rid)

        state = panel.state_text()
        assert state != "完成", state
        # 措辞锚点用"规划"而不是工程词"降级"：状态行给普通用户看，不该出现
        # 内部术语。要钉的是"这一轮说清了是规划没做完"，不是某个术语。
        assert "规划" in state, state
        assert "已有资料" in _last_bubble(panel).conclusion()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_b2_partial_work_says_what_was_written_and_what_was_not(tmp_path):
    """反例 5：部分产物 + 回复失败 → 已写/未写分开说。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "改两个文件")
        journal = _b2_journal(panel)
        journal.note_tool_started("c1", "fs_write")
        journal.note_tool_result("c1", "fs_write", True)
        journal.note_tool_started("c2", "fs_write")
        journal.note_tool_result("c2", "fs_write", False, code="exec_nonzero")
        journal.note_generation_terminal("completed", code="")
        _b2_finish(panel, service, rid)

        state = panel.state_text()
        assert state != "完成", state
        assert "1" in state and "没做成" in state, state
        conclusion = _last_bubble(panel).conclusion()
        assert "1 个动作已经生效" in conclusion, conclusion
        assert "1 个动作没做成" in conclusion, conclusion
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_b2_an_old_journal_without_codes_still_shows_the_plain_completion(tmp_path):
    """反例 6：旧记录（没有新码）→ 读得出来、不崩、按「只知道 completed」显示。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "随便聊聊")
        _b2_finish(panel, service, rid, "好的")
        _settle_delivery(panel)
        assert panel.state_text() == "完成"
        assert _last_bubble(panel).conclusion() == "", "常态成功不额外加结论行"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_b2_each_degraded_terminal_keeps_its_own_wording(tmp_path):
    """§4 的收敛判据：同一批码在面板上不许出现同一句话（一码一句）。"""
    from pet.assistant import terminal_report as report_mod
    from pet.assistant import turn_journal as journal_mod

    seen = {}
    codes = [journal_mod.REASON_ROUNDS_EXHAUSTED,
             journal_mod.REASON_OUTPUT_TRUNCATED,
             journal_mod.REASON_PLANNER_DEGRADED,
             journal_mod.REASON_TIME_EXHAUSTED]
    for index, code in enumerate(codes):
        base = tmp_path / f"p{index}"
        base.mkdir(exist_ok=True)
        panel, service, _cfg = _panel(base)
        try:
            rid = _send(panel, service, "干活")
            _b2_journal(panel).note_generation_terminal("completed", code=code)
            _b2_finish(panel, service, rid)
            text = panel.state_text()
            assert text == report_mod.state_text_for(code), (code, text)
            assert text not in seen, f"{code} 与 {seen.get(text)} 共用「{text}」"
            seen[text] = code
        finally:
            panel.deleteLater()
            _pump_deferred()


def test_b2_the_header_shows_the_executor_root_and_the_restart_note(tmp_path, monkeypatch):
    """反例 7 + 8：三个根不同时都显示；改了没重启明说「重启后生效」。

    A1 改写：这三条事实的落点从细头那一行换成「更多 › 位置」下面那一句（细头不再重复
    工作区），判定条件与文案逐字不变。
    """
    from types import SimpleNamespace

    panel, _service, cfg = _panel(tmp_path)
    write = tmp_path / "新目录"
    exec_root = tmp_path / "旧目录"
    write.mkdir()
    exec_root.mkdir()
    try:
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(write))
        monkeypatch.setattr(
            "pet.chat.exec_runtime.peek_exec_runtime",
            lambda: SimpleNamespace(
                coordinator=SimpleNamespace(workspace_root=str(exec_root)),
                workspace_root=str(exec_root)))
        panel.refresh_status()

        # A1 改写：三根与"重启后生效"从顶栏搬到「更多 › 位置」那一行（顶栏不再重复工作区）。
        # 2026-11-01 ops5.5 复审尾巴：写根那一句由**细头那颗工作区按钮**说（短名归一化后的
        # 「工作区 新目录」），浮层事实行只说按钮没说的部分——不许再把同一句重复一遍。
        assert panel.workspace_button.text() == "工作区 新目录", panel.workspace_button.text()
        facts = panel.workspace_fact_text()
        assert "工作区" not in facts, f"浮层事实行把按钮那一句又说了一遍：{facts!r}"
        assert "执行 旧目录" in facts, facts
        assert "重启后生效" in facts, facts
        assert "工作区" not in panel.status_text()
        tooltip = panel.workspace_button.toolTip()
        assert "重启" in tooltip and "执行根" in tooltip, tooltip
        assert "执行根" not in panel.status_label.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_b2_the_stop_sentence_has_one_source_for_panel_and_card():
    """I-1 收敛：状态行短句与消息格结论句都来自同一份词表（不再各写一套）。"""
    from pet.assistant import terminal_report as report_mod

    assert report_mod.STOPPED_STATE == "已停下"
    assert report_mod.STOPPED_CONCLUSION == "已按你的要求停下，这一轮没有做完。"
    assert asst_cards.STOPPED_CONCLUSION is report_mod.STOPPED_CONCLUSION
    assert asst_cards.STOPPED_STEP is report_mod.STOPPED_STEP


# --------------------------------------------------------------------------
# R1-A / A1：单列外壳（撤常驻侧栏 → 历史 / 设置 / 任务记录整页 → 顶栏补「新对话」）
#
# 这一批是**结构性迁移**：主区不再有常驻侧轨，历史、设置、任务记录各占主区一整页，
# 同一时刻只有一页可见。下面每条都钉一个**公开行为**（不是实现细节）：
# 页面切换的现场保存/恢复、忙时的可达性、rail_visible 的真实语义、内容列宽度合同、
# 以及"辅助页只是主区的一页"这件事带来的三条硬约束（不建第二个关闭控件、
# 不挂整树阴影、隐藏页由 Qt 焦点链自然跳过而不是 setEnabled(False)）。
# --------------------------------------------------------------------------
def _pages(panel) -> list:
    return [panel.page_stack.widget(index)
            for index in range(panel.page_stack.count())]


def _widget_census(panel) -> dict[str, int]:
    """同类控件计数（`findChildren`）——进页返回 30 次之后必须回到同一个平台值。"""
    census: dict[str, int] = {}
    for widget in panel.findChildren(QWidget):
        name = type(widget).__name__
        census[name] = census.get(name, 0) + 1
    return census


def test_the_body_has_the_standing_rail_and_no_header_entries(tmp_path):
    """2026-11-01 结构回接：body 是 [常驻侧栏, 主区]；细头里不再有那三个入口。

    被本用例取代的旧断言（A1 那一版）："`not hasattr(panel, "rail")` + 顶栏三个文字
    按钮 + 设置/任务记录只剩「更多」菜单里两条"。侧栏回来了，入口回去了，菜单没有了：
    工作区那一格自己弹浮层（`panel.workspace_menu`）。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        # 1) 侧栏常驻在 body 里，是主区的兄弟
        rail = panel.sidebar
        assert rail.objectName() == "assistant-rail"
        assert panel._body_layout.count() == 2, "body 是 [侧栏, 主区]"
        assert panel._body_layout.itemAt(0).widget() is rail
        assert panel._body_layout.itemAt(1).widget() is panel.main_frame
        assert panel.main_frame.width() == (
            panel.width() - 2 * theme.SHELL_MARGIN - 2 * theme.WINDOW_FRAME
            - rail.width()), panel.main_frame.width()

        # 2) 侧栏里那颗「新对话」是**文字按钮 + 矢量加号**，不写没注册的快捷键
        button = rail.new_session_button
        assert button.text() == "新对话"
        assert button.accessibleName() == "新对话"
        assert button.parent() is not panel.header
        assert "	" not in button.text() and "Ctrl" not in button.text()
        assert button.toolTip() == "" or "Ctrl" not in button.toolTip(), (
            "没有注册的快捷键不写提示")
        assert not button.icon().isNull(), "加号是共享矢量线稿，不是文字字符"

        # 3) 细头里没有入口按钮，只剩工作区那一格与它自己的浮层
        assert panel.workspace_button.objectName() == "assistant-workspace"
        assert panel.workspace_button.parent() is panel.header
        assert panel.workspace_menu.actions(), "工作区浮层里那行可复制路径还在"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_history_settings_and_task_log_are_whole_pages_of_the_main_area(tmp_path):
    """设置 / 任务记录 / 旧数据迁移是主区里的一页，共用同一个栈，同一时刻只有一页可见。

    2026-11-01 结构回接：历史页撤掉（会话列表在常驻侧栏里），栈从 4 页变 3 页。
    2026-11-10 R2-Final 又回到 4 页：新加的是「旧数据迁移」，它与另外两页共用同一套
    页骨架（页头 + 返回对话 + 整页接管主区），不是第二个导航体系。

    三张辅助页都保留 96px 品牌栏，主区页栈同一时刻只显示一页；会话列表由
    同一个按需会话库承载，不复制第二份。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.page_stack.objectName() == "assistant-pages"
        assert panel.page_stack.count() == 4
        assert [panel.page_stack.widget(i) for i in range(4)] == [
            panel.conversation_page, panel.settings_page, panel.task_log_page,
            panel.migration_page]
        assert panel.current_page() == "conversation"
        assert panel.rail_visible() is True

        #: 站点 → 这一页该不该显示品牌栏
        rail_expectations = {
            "settings": True,
            "task_log": True,       # 任务记录不动侧栏
            "migration": True,      # 旧数据迁移不动侧栏
        }
        for opener, name in ((panel.open_settings, "settings"),
                             (panel.open_task_log, "task_log"),
                             (panel.open_migration, "migration")):
            opener()
            app.processEvents()
            assert panel.current_page() == name
            visible = [page for page in _pages(panel) if page.isVisible()]
            assert len(visible) == 1 and visible[0] is panel.page_stack.currentWidget()
            # 每一页都占满主区（不是浮层、不是压窄主区的卡片）
            page = panel.page_stack.currentWidget()
            assert page.width() == panel.page_stack.width(), (name, page.width())
            assert page.height() == panel.page_stack.height(), (name, page.height())
            assert page.parent() is panel.page_stack
            # 所有辅助页都保留品牌栏。
            assert panel.rail_visible() is rail_expectations[name], (name, panel.rail_visible())
            # 页内只有一个「返回对话」出口，且它真的能回去
            back = panel.page_back_button()
            assert back is not None and back.text() == "返回对话"
            assert back.isEnabled() and not back.isHidden()
            back.click()
            app.processEvents()
            assert panel.current_page() == "conversation"
            assert panel.rail_visible() is True, (name, "回到对话页会话栏必须在")
        # 侧栏入口复用按需会话库里的同一份列表（没有复制第二份）
        assert panel.isAncestorOf(panel.session_library)
        assert panel.session_library.isAncestorOf(panel.session_list)
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_aux_pages_build_no_second_close_control_and_no_drop_shadow(tmp_path):
    """窗口按钮仍只在外壳顶栏；辅助页不许再建关闭控件，也不许挂整树阴影。"""
    from PySide6.QtWidgets import QGraphicsDropShadowEffect as _Shadow
    from PySide6.QtWidgets import QPushButton as _QPushButton

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel.open_settings()
        panel.open_task_log()
        app.processEvents()
        # 1) 关闭控件有且只有一个，而且在**外壳**里（不是任何一页里）
        closes = panel.findChildren(_QPushButton, "assistant-window-close")
        assert closes == [panel.close_button], closes
        assert panel.close_button.parent() is panel.window_controls
        assert panel.window_controls.parent() is panel.shell
        # 2) 两张辅助页里没有第二个窗口关闭控件；偏好文案含“关闭窗口”不算窗口按钮。
        for page in (panel.settings_page, panel.task_log_page):
            for button in page.findChildren(_QPushButton):
                assert button.text() not in {"关闭", "收起"}, (page.objectName(), button.text())
                assert button.accessibleName() not in {"关闭", "收起"}
                assert "close" not in button.objectName().lower(), button.objectName()
        # 3) 整块面板没有一枚 QGraphicsDropShadowEffect（旧抽屉那一枚已删）
        assert panel.findChildren(_Shadow) == []
        for widget in (panel.main_frame, panel.settings_page,
                       panel.task_log_page, panel.sidebar):
            assert widget.graphicsEffect() is None
        for widget in panel.settings_page.findChildren(QWidget):
            assert widget.graphicsEffect() is None, widget.objectName()
        # 4) 也没有遮罩了（整页接管不需要渐变遮罩）
        assert not hasattr(panel, "scrim")
        assert panel.findChild(QWidget, "assistant-scrim") is None
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_hidden_pages_are_never_disabled_and_cannot_take_focus(tmp_path):
    """隐藏页靠"不可见"被 Qt 焦点链跳过——绝不用 `setEnabled(False)`（会停掉后台更新）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        panel.open_settings()
        app.processEvents()
        # 1) 四页全部仍然 enabled：后台更新不能因为换页停掉
        for page in _pages(panel):
            assert page.isEnabled(), page.objectName()
        # 2) 只有当前页可见，其余页里的可聚焦控件都不可见（焦点链因此跳过它们）
        current = panel.page_stack.currentWidget()
        for page in _pages(panel):
            if page is current:
                continue
            assert page.isHidden(), page.objectName()
            for widget in page.findChildren(QWidget):
                if widget.focusPolicy() != Qt.FocusPolicy.NoFocus:
                    assert not widget.isVisible(), (
                        f"{page.objectName()} 隐藏时 {widget.objectName()} 仍然可见")
        # 3) 进页先把焦点交给那一页的出口，再按 Tab：焦点链不往隐藏的对话页里跳
        assert QApplication.focusWidget() is panel.page_back_button()
        for _ in range(8):
            current = QApplication.focusWidget() or panel
            QTest.keyClick(current, Qt.Key.Key_Tab)
            app.processEvents()
            landed = QApplication.focusWidget()
            assert landed is not None
            assert not panel.conversation_page.isAncestorOf(landed), (
                "Tab 跳进了隐藏的对话页：焦点链没跳过它")
        # 返回之后输入区又拿得回焦点
        panel.back_to_conversation()
        app.processEvents()
        assert QApplication.focusWidget() is panel.input
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_entering_a_page_keeps_scroll_text_and_cursor_and_returns_them(tmp_path):
    """进页保存触发控件 / 对话滚动值 / 输入文字与光标；返回时恢复，焦点回输入区。"""
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        rid = _send(panel, service, "写一段长回答")
        service.finished.emit(rid, "很长的回答。\n\n" + ("段落内容。\n\n" * 60))
        _pump_deferred()
        bar = panel.conversation.verticalScrollBar()
        assert bar.maximum() > 0, "先要真的能滚"
        bar.setValue(120)
        app.processEvents()
        assert bar.value() == 120 and panel._stick_to_bottom is False

        panel.set_input_text("还没发出去的一句话")
        cursor = panel.input.textCursor()
        cursor.setPosition(3)
        panel.input.setTextCursor(cursor)
        panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()
        assert QApplication.focusWidget() is panel.input

        panel.open_settings()
        app.processEvents()
        # 触发控件被记下来了（回到对话后按裁决把焦点交给输入区）
        assert panel.page_return_trigger() is panel.input

        panel.back_to_conversation()
        app.processEvents()
        assert panel.current_page() == "conversation"
        assert panel.input_text() == "还没发出去的一句话", "往返不许吞掉未发送的文字"
        assert panel.input.textCursor().position() == 3, "光标位置也要回来"
        assert panel.conversation.verticalScrollBar().value() == 120, (
            "滚动位置要回到离开前那一处，不能被拽到底")
        assert QApplication.focusWidget() is panel.input, "返回后焦点回输入区"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_the_settings_page_is_the_only_carrier_of_its_state(tmp_path):
    """设置页状态只归那个页面对象：面板不另存一份（B3 改写：草稿机制删除之后）。

    原文钉的是"草稿仍由抽屉持有、没有第二份草稿存储"。即时写入之后没有草稿，但
    "唯一持有者"这条结构判据仍然成立且值得钉：页实例必须复用、面板上不许出现第二份
    设置状态（`_page_settings_draft` 之类的影子账本）。
    """
    from pet.assistant import settings as asst_settings

    panel, _, cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel.open_settings()
        app.processEvents()
        drawer = panel.settings_drawer
        assert isinstance(drawer, asst_settings.AssistantSettingsDrawer)
        drawer.rows["chat_agent_write_root"].setText("D:/唯一持有者的值")
        drawer._save_write_root()
        # 换页往返之后实例与值都还在（不是面板另存了一份）
        panel.open_task_log()
        app.processEvents()
        panel.back_to_conversation()
        app.processEvents()
        panel.open_settings()
        app.processEvents()
        assert panel.settings_drawer is drawer, "页实例必须复用，不重建"
        assert drawer.rows["chat_agent_write_root"].text() == "D:/唯一持有者的值"
        assert drawer.is_dirty() is False, "即时写入之后没有草稿态"
        assert cfg.get("chat_agent_write_root") == "D:/唯一持有者的值"
        assert not hasattr(panel, "_page_settings_draft")
        assert panel.settings_draft_owner() is drawer
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_busy_can_open_a_page_and_stop_stays_reachable(tmp_path):
    """忙时可以进辅助页，但「停止」仍可达；「返回对话」只出现一次（右侧按钮）。"""
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        rid = _send(panel, service, "长任务")
        assert panel._busy is True
        for opener, name in ((panel.open_settings, "settings"),
                             (panel.open_task_log, "task_log")):
            opener()
            app.processEvents()
            assert panel.current_page() == name, "忙时不许把入口拿掉"
            # 2026-10-31：旧文案是「仍在运行 · 返回对话」，而它右侧本来就是可点的
            # 「返回对话」按钮——同一句话在一行里出现两次，且左边那半不可点。
            # 现在状态只说状态；出口只留右侧那一个按钮。
            text = panel.page_busy_text()
            assert text == "仍在运行", text
            stop = panel.page_stop_button()
            assert stop is not None and stop.isEnabled() and not stop.isHidden()
            back = panel.page_back_button()
            assert back.isEnabled() and not back.isHidden()
        # 页上的停止键走的是同一条停止路径
        before = service.stopped_calls
        panel.page_stop_button().click()
        app.processEvents()
        assert service.stopped_calls == before + 1
        # 回到对话页之后，输入区旁边的停止键还在
        panel.back_to_conversation()
        app.processEvents()
        assert panel.current_page() == "conversation"
        assert not panel.stop_button.isHidden()
        # 空闲时那条「仍在运行」不存在
        service.stopped.emit(rid)
        _pump_deferred()
        panel.open_settings()
        app.processEvents()
        assert panel.page_busy_text() == ""
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_open_settings_and_open_task_log_have_no_disabled_semantics(tmp_path):
    """`open_settings` / `open_task_log` 今天没有禁用语义——忙时也不许给它们加。"""
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        _send(panel, service, "长任务")
        assert panel._busy is True
        assert panel.sidebar.settings_button.isEnabled(), "忙时「设置」入口不许置灰"
        assert panel.sidebar.task_log_button.isEnabled(), "忙时「任务记录」入口不许置灰"
        panel.open_settings()
        app.processEvents()
        assert panel.current_page() == "settings"
        panel.open_task_log()
        app.processEvents()
        assert panel.current_page() == "task_log"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_rail_visible_is_a_real_query_of_the_current_page(tmp_path):
    """`rail_visible()` 是对**控件本身**的查询：它现在回答"当前这一页有没有收起侧栏"。

    被改写的旧断言（A1）说"侧栏常驻 ⇒ 每一页都为真"，2026-11-01 那版还专门钉了
    「设置页接管的是主区，侧栏不动」。B7a 裁定之后那句话正好反了：设置页收起会话栏
    （它要拿全幅主区），其余各页不收。所以这条探针现在的语义是**"当前页是否收起侧栏"**
    的真查询——三种页两种读数，而且它读的仍是"会话列表此刻在不在屏上"，不是常量：
    最后一段手动藏掉会话列表，它照样立刻变假。
    """
    panel, _, _ = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        assert panel.current_page() == "conversation"
        assert panel.rail_visible() is True, "对话页：会话列表在屏上"
        panel.open_settings()
        app.processEvents()
        assert panel.rail_visible() is True, "设置页：品牌栏保持可见"
        assert panel.sidebar.isVisible()
        panel.back_to_conversation()
        app.processEvents()
        assert panel.rail_visible() is True, "回到对话页：会话栏回来"
        panel.open_task_log()
        app.processEvents()
        assert panel.rail_visible() is True, "任务记录页不动侧栏"
        panel.back_to_conversation()
        app.processEvents()
        assert panel.rail_visible() is True
        # 真的藏起来时为假（常量会让这条红）
        panel.sidebar.session_list.hide()
        assert panel.rail_visible() is False
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_the_header_drops_the_workspace_and_more_carries_a_copyable_path(tmp_path):
    """工作区不再占顶栏：它进「更多」菜单，作为一行**可复制**的路径信息。"""
    from pet.assistant import turn as asst_turn

    panel, _, cfg = _panel(tmp_path)
    workspace = tmp_path / "工作区"
    workspace.mkdir()
    try:
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(workspace))
        panel.refresh_status()
        app.processEvents()
        header = panel.status_text()
        assert "工作区" not in header, header
        assert "工作区" not in panel.status_label.text(), "顶栏不重复工作区"
        # 模型名仍在同一行的 tooltip 上
        assert cfg.chat_settings().active_config.model in panel.status_label.toolTip()
        # 工作区是可编辑/可浏览/可提交的真路径，不只是只读说明。
        line = panel.workspace_path_edit
        assert not line.isReadOnly()
        assert line.text() == str(asst_turn.workspace_facts(cfg).write_root)
        assert str(workspace) in line.text()
        line.selectAll()
        assert line.hasSelectedText()
        assert line.selectedText() == line.text()
        assert panel.workspace_menu.findChild(QWidget, "assistant-workspace-browse") is not None
        # 一个提交路径（2026-11-24）：手输回车 + 「选择…」选完即生效，不再有第二颗
        # 「使用这个目录」——一次切换不该要两步。
        assert panel.workspace_menu.findChild(
            QWidget, "assistant-workspace-apply") is None
        # 事实行只在"写根之外还有话说"（执行根/可读根/待重启）时出现；否则它不重复路径行。
        # 这一条不能依赖本进程有没有装配过执行器（那会让断言随用例顺序漂移）。
        # 2026-11-01 ops5.5 复审尾巴：写根那一句归细头那颗按钮（`workspace_parts()[0]`），
        # 事实行只说剩下的部分——同一句话不许在同一个浮层里出现两次。
        parts = asst_turn.workspace_parts(
            cfg, facts=asst_turn.workspace_facts(cfg))
        assert panel.workspace_button.text() == parts[0], (
            panel.workspace_button.text(), parts)
        assert panel.workspace_fact_text() == " · ".join(parts[1:]), (
            panel.workspace_fact_text(), parts)
        # 只读档位下，那一行说的是真话（不是一个路径）
        cfg.set("chat_agent_write_enabled", False)
        panel.refresh_status()
        app.processEvents()
        assert "只读" in panel.workspace_fact_text(), panel.workspace_fact_text()
        assert panel.workspace_path_edit.isHidden()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_a_long_title_elides_and_never_squeezes_the_close_button(tmp_path):
    """顶栏标题允许省略一行；长标题不许把关闭按钮挤出可点区域。

    2026-11-11 D3.3：细头只在**用户起过名字**时才有字（不再复述用户首句），所以这里先
    真的改一次名；省略与"不许挤掉关闭按钮"的判据一字未改。
    """
    panel, service, cfg = _panel(tmp_path)
    long_title = "把下载文件夹里的截图按月份归档并生成一份清单备用再顺手写一份说明文档"
    try:
        rid = _send(panel, service, long_title)
        service.finished.emit(rid, "好了")
        _pump_deferred()
        assert panel.rename_session(panel.current_session_id(), long_title) is True
        panel._sync_header_title()
        for width, height in ((860, 580), (940, 680)):
            panel.resize(width, height)
            panel.show()
            app.processEvents()
            full = panel.header_title()
            shown = panel.title_label.text()
            advance = QFontMetrics(panel.title_label.font()).horizontalAdvance(full)
            assert advance > panel.title_label.width(), (width, advance)
            assert shown.endswith("…"), (width, shown)
            assert len(shown) < len(full)
            assert panel.title_label.toolTip() == full, "完整标题在悬停里"
            # 关闭按钮仍在可点位置：顶栏右缘、且没有被标题压住
            controls = panel.window_controls
            assert controls.x() + controls.width() <= panel.shell.width() - 6, (
                controls.geometry(), panel.shell.width())
            assert panel._header_row.contentsMargins().right() >= controls.width(), (
                "顶栏右端要给浮层窗口按钮留位")
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_new_session_is_a_plain_text_button_and_explains_why_it_is_off(tmp_path):
    """「新对话」忙时禁用并说明原因；空闲时一键回到一个新会话。"""
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        assert panel.new_session_button.isEnabled() is True
        assert panel.new_session_disabled_reason() == ""

        first = panel.session.session_id
        panel.new_session_button.click()
        app.processEvents()
        assert panel.session.session_id != first

        rid = _send(panel, service, "长任务")
        app.processEvents()
        assert panel.new_session_button.isEnabled() is False
        reason = panel.new_session_disabled_reason()
        assert reason and "停止" in reason, reason
        assert reason in panel.new_session_button.toolTip()
        # 直调入口的语义不变：忙时拒绝（不偷偷切会话）
        before = panel.session.session_id
        panel.new_session()
        assert panel.session.session_id == before
        service.stopped.emit(rid)
        _pump_deferred()
        assert panel.new_session_button.isEnabled() is True
        assert panel.new_session_disabled_reason() == ""
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_thirty_page_round_trips_do_not_grow_the_widget_count(tmp_path):
    """进页/返回 30 次之后同类控件数回到平台值（复用实例，不是每次重建）。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        # 预热：第一轮把懒建的页建出来（之后再建就是缺陷）；设置页首个 show/resize
        # 才装配页签内容（含鱼群页），预热里要让这次装配完成。
        panel.open_settings()
        app.processEvents()
        panel.open_task_log()
        panel.open_history()
        panel.back_to_conversation()
        app.processEvents()
        baseline = _widget_census(panel)
        for _ in range(30):
            for opener in (panel.open_settings, panel.open_task_log, panel.open_history):
                opener()
                app.processEvents()
                panel.back_to_conversation()
                app.processEvents()
        assert _widget_census(panel) == baseline
        assert panel.settings_drawer is not None
        assert panel.task_log_drawer is not None
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_the_content_column_is_min_of_760_and_available_minus_48(tmp_path):
    """内容列 = `min(960, 可用宽度 − 48)`；两侧至少 24；顶栏/输入/辅助页标题共用同一条轴。"""
    panel, _, _ = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        measured = []
        for width, height in ((1200, 800), (940, 680), (860, 580)):
            panel.resize(width, height)
            app.processEvents()
            available = panel.page_stack.width()
            axis = panel.content_axis()
            margins = panel.conversation_layout.contentsMargins()
            column = available - margins.left() - margins.right()
            measured.append((width, available, axis, column))
            assert axis >= theme.CONTENT_AXIS_MIN, (width, axis)
            assert margins.left() >= theme.CONTENT_AXIS_MIN
            assert margins.right() >= theme.CONTENT_AXIS_MIN
            assert column == min(theme.CONTENT_COLUMN_MAX, available - 48), (
                width, available, column)
            # 标题、输入区、辅助页标题共用同一条左缘
            assert margins.left() == axis
            assert panel._header_row.contentsMargins().left() == axis
            assert panel._bottom_layout.contentsMargins().left() == axis
            panel.open_settings()
            app.processEvents()
            assert panel.page_head_margins()[0] == panel.content_axis(), (
                "辅助页标题要和正文同一条轴")
            panel.back_to_conversation()
            app.processEvents()
        # 三档实测数字（报告里贴的就是这一行）
        print("A1 三档内容列实测：", measured)

        # 窄端：窗口宽度掉到 760 以下时轴收到 24 下限，列 = 可用 − 48
        # （窗口最小宽是 860，这里刻意把下限放开，只为验证轴的兜底算法）
        panel.setMinimumSize(0, 0)
        panel.resize(700, 580)
        app.processEvents()
        available = panel.page_stack.width()
        axis = panel.content_axis()
        margins = panel.conversation_layout.contentsMargins()
        column = available - margins.left() - margins.right()
        assert axis == theme.CONTENT_AXIS_MIN, (available, axis)
        assert column == available - 48, (available, column)
        # 2026-11-01 结构回接：主区可用宽度还要再减掉侧栏（700 是窄端 → 侧栏 200）
        assert available == (700 - 2 * theme.SHELL_MARGIN - 2 * theme.WINDOW_FRAME
                             - panel.sidebar.width()), available
        assert panel.sidebar.width() == 64
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_the_conversation_goes_back_to_the_layout_manager(tmp_path):
    """普通对话回到布局管理器：只有进页/返回/resize 摆一次浮层，滚动不再手摆几何。"""
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        rid = _send(panel, service, "写长一点")
        service.finished.emit(rid, "正文。\n\n" * 200)
        _pump_deferred()
        calls = []
        panel._layout_floating = lambda: calls.append(1)
        bar = panel.conversation.verticalScrollBar()
        for value in range(0, min(bar.maximum(), 400), 40):
            bar.setValue(value)
            app.processEvents()
        assert calls == [], "滚动期间一次浮层几何都不该重算"
        # resize 时才摆一次
        panel.resize(960, 690)
        app.processEvents()
        assert calls == [1], calls
        # 进页/返回各摆一次
        panel.open_settings()
        app.processEvents()
        panel.back_to_conversation()
        app.processEvents()
        assert calls == [1, 1, 1], calls
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a1_no_visual_timer_keeps_running_while_a_page_is_shown(tmp_path, monkeypatch):
    """辅助页显示时视觉 timer 为 0；静止空闲时也一枚都不在跑。

    判据是面板自己那份**装饰性计时器集合** `panel._visual_timers()`（会话行的转圈 +
    步骤节点的脉冲），不是面板上"所有周期 timer"：这条用例的公开语义本来就是视觉
    timer。业务侧那枚示数节流（`_warm_timer`，80ms 的预热轮询）在进程还没预热完时
    本来就在跑，它不是装饰动画，拿它判红等于把业务当缺陷——上一版正是这么写的，
    于是这条用例只能在"整文件跑到它时预热恰已完成"的顺序下才绿。

    "该转的接着转"那句前面把平台判据钉成"允许动画"：offscreen 平台恒报"减少动画"，
    视觉 timer 本来就不许转（`tests/test_assistant_motion.py` 钉的另一条），在这里读到的
    空列表会是平台的答案。本用例问的是**页面切换**要不要停表，与系统开关无关。
    """
    monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        # 空闲：视觉 timer 一枚都不许在跑（单发的阴影收敛表本来就不在这份集合里）
        assert panel._visual_timers(), "视觉 timer 集合本身要存在（会话行那枚转圈）"
        assert [timer for timer in panel._visual_timers() if timer.isActive()] == []
        # 集合里只有装饰性 timer：业务 timer 混进来，上面那条就成了半句空话
        assert panel._warm_timer not in panel._visual_timers()
        rid = _send(panel, service, "跑一条命令")
        service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：pytest -q")
        service.activity.emit(rid, "status", "📁 正在查看目录：下载")
        _pump_deferred()
        assert panel._visual_timers(), "运行中本来就有视觉 timer（脉冲/转圈）"
        panel.open_settings()
        app.processEvents()
        assert [timer for timer in panel._visual_timers() if timer.isActive()] == [], (
            "辅助页显示时视觉 timer 必须停")
        # 后台仍在跑：新到的播报不许把视觉 timer 重新点起来
        service.activity.emit(rid, "status", "✍️ 正在写 归档清单.md")
        _pump_deferred()
        assert [timer for timer in panel._visual_timers() if timer.isActive()] == []
        # 回到对话页：该转的接着转
        panel.back_to_conversation()
        app.processEvents()
        assert [timer for timer in panel._visual_timers() if timer.isActive()]
        service.stopped.emit(rid)
        _pump_deferred()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# -------------------------------------------- 输入区贴底 + 唯一输入对象（结构回接版）
# 2026-11-01 结构回接（ops5.5 评审）：**输入区在所有状态都贴页底**。A2 那版把
# "欢迎块 + 输入区"整组抬到光学中心，代价是发出第一条消息时输入框往上跳一次；现在
# 欢迎块自己在它那片空间里居中，输入区的几何一位都不动。仍然只有**一个**输入对象，
# 也不重挂父级（重挂会丢焦点与输入法状态）。附件错误必须一直看得见，空闲时状态行
# 不再常驻「就绪」。


def _widget_rect(parent, widget):
    """子控件在 parent 坐标系里的矩形（几何断言一律走这里，不读 layout 的内部状态）。"""
    origin = widget.mapTo(parent, QPoint(0, 0))
    return QRect(origin, widget.size())


def _composer_top_in_page(panel) -> int:
    """输入区顶端在**对话页**坐标系里的 y（页高就是它的分母）。"""
    return panel.composer.mapTo(panel.conversation_page, QPoint(0, 0)).y()


def _in_page_percent(panel, y: int) -> float:
    page = panel.conversation_page
    return 100.0 * float(y) / max(1, page.height())


def test_the_same_composer_stays_at_the_bottom_in_every_state(tmp_path):
    """输入区贴底：空态与消息态**同一个位置**，而且始终是同一个控件、同一个父级。

    被本用例取代的旧断言（A2）："空态输入区顶端进到页高 80% 以内 + 上下留白相等 +
    空态与消息态相差 40px 以内"。那条记录的是"整组抬到光学中心"的产品决定；结构回接
    之后输入区不再移动，所以判据换成"两种状态的顶端 y 完全相等 + 都贴页底"。

    四条一起钉：
    1. 面板里只有一个 `AttachmentTextEdit`，而且它就是 `panel.input`；
    2. 空态时输入区已经在页底（> 页高 82%），欢迎块在内容区垂直居中；
    3. 发出第一条消息之后位置一位不动（`==`，不是"差不多"）；
    4. 回到空态也回到同一个位置；对象身份与父控件全程不变。
    """
    from pet.chat.attachment_tray import AttachmentTextEdit

    panel, service, _ = _panel(tmp_path)
    try:
        for width, height in ((860, 580), (940, 680), (1200, 800)):
            panel.resize(width, height)
            panel.show()
            app.processEvents()
            composer = panel.composer
            parent = composer.parent()
            editors = panel.findChildren(AttachmentTextEdit)
            assert len(editors) == 1, f"{width}×{height}：面板里只许有一个输入框"
            assert editors[0] is panel.input

            assert panel.empty_state_visible()
            # 欢迎块整块都在（没有被夹成滚动条）
            assert panel.empty_page.verticalScrollBar().maximum() == 0, (
                f"{width}×{height}：空态被夹成滚动了")
            empty_top = _composer_top_in_page(panel)
            page = panel.conversation_page
            assert page.height() - empty_top - composer.height() == 16, (
                f"{width}×{height}：空态输入区没贴底"
                f"（{_in_page_percent(panel, empty_top):.1f}%）")
            holder = panel.empty_state._holder
            viewport = panel.empty_page.viewport()
            center = holder.mapTo(viewport, holder.rect().center()).y()
            assert abs(center - viewport.rect().center().y()) <= 24, (
                width, height, center, viewport.height())

            rid = _send(panel, service, "把下载文件夹的截图归档一下")
            app.processEvents()
            assert panel.composer is composer, "换状态不许换控件"
            assert panel.composer.parent() is parent, "移位不靠重挂父级"
            assert not panel.empty_state_visible()
            down = _composer_top_in_page(panel)
            assert down == empty_top, (
                f"{width}×{height}：输入区从 {empty_top} 跳到了 {down}")
            assert page.height() - down - composer.height() == 16
            assert len(panel.findChildren(AttachmentTextEdit)) == 1

            service.finished.emit(rid, "归档完了。")
            _pump_deferred()
            panel.new_session()
            _pump_deferred()
            assert panel.empty_state_visible()
            assert panel.composer is composer and panel.composer.parent() is parent
            assert _composer_top_in_page(panel) == empty_top, (
                f"{width}×{height}：回到空态没回到同一个底部")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_an_idle_panel_does_not_keep_a_ready_row_sitting_there(tmp_path):
    """A2：空闲时不再常驻「就绪」——没有事实可说的时候整行（含小圆点）收起。"""
    panel, service, _ = _panel(tmp_path)
    try:
        assert panel.empty_state_visible()
        assert "就绪" not in panel.state_text(), panel.state_text()
        assert panel.state_label.isHidden() is True, "空闲时状态行整行不占位"
        assert panel.state_label.isVisibleTo(panel) is False
        assert panel.status_dot.isHidden() is True, "只剩一枚小圆点是噪音"
        # 有真实事实时状态行照样出现（不是把状态行整个删掉）
        rid = _send(panel, service, "做件事")
        app.processEvents()
        assert panel.state_label.isVisibleTo(panel) is True
        assert panel.state_text() == "正在处理…"
        service.stopped.emit(rid)
        _pump_deferred()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_attachment_alone_is_enough_to_send(tmp_path):
    """A2：空文本时发送键禁用；**只有附件**（一个字的正文都没有）时也能发。"""
    panel, service, _ = _panel(tmp_path)
    try:
        assert panel.input_text() == ""
        assert panel.send_enabled() is False
        panel.set_input_text("   ")
        app.processEvents()
        assert panel.send_enabled() is False, "全空白也算空输入"

        doc = tmp_path / "归档清单.md"
        doc.write_text("# 归档清单\n\n- 截图 → 图片/截图\n", encoding="utf-8")
        added = panel.add_attachments([doc])
        _pump_deferred()
        assert added == [doc.resolve()]
        assert panel.input_text().strip() == ""
        assert panel.send_enabled() is True, "只有附件也能发"

        panel.send_message()
        _pump_deferred()
        assert len(service.sent) == 1, "仅附件的这一句要真的发出去"
        sent = service.sent[-1][0][-1]
        assert "请分析这些附件" in sent["content"], sent["content"]
        assert "归档清单.md" in sent["content"]
        assert panel.session.messages[-1].role == "user"
        assert "附件：归档清单.md" in panel.session.messages[-1].content
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_860_window_with_a_long_draft_keeps_send_and_stop_reachable(tmp_path):
    """A2：860 档 + 200 字以上多行草稿，发送键与停止键都还在窗口里、没被输入区挤掉。

    输入区有自己的上限（`theme.COMPOSER_MAX_HEIGHT`）：到顶之后在框内滚动，不再继续
    长高。所以两枚键永远拿得到——这里量的是**真实几何**，不是"代码里应该有"。
    """
    from pet.assistant import theme

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(860, 580)
        panel.show()
        app.processEvents()
        draft = "\n".join(
            f"第 {index} 行：把下载目录里的截图按月份归档，并写一份清单给我。"
            for index in range(10))
        assert len(draft) > 200, len(draft)
        panel.set_input_text(draft)
        app.processEvents()
        assert panel.composer.height() == min(theme.COMPOSER_MAX_HEIGHT, int(panel.height() * .35)), (
            "长草稿到顶就该停在上限（%d），实测 %d"
            % (theme.COMPOSER_MAX_HEIGHT, panel.composer.height()))

        rid = _send(panel, service, "长任务")
        panel.set_input_text(draft)
        app.processEvents()
        assert panel.send_button.isVisibleTo(panel)
        assert panel.stop_button.isVisibleTo(panel), "忙时的停止键必须在"
        window = panel.rect()
        input_rect = _widget_rect(panel, panel.input)
        for name, widget in (("发送", panel.send_button), ("停止", panel.stop_button)):
            rect = _widget_rect(panel, widget)
            assert window.contains(rect), f"{name}键跑出窗口了：{rect}"
            assert rect.width() >= 32 and rect.height() >= 32, f"{name}键命中区太小"
            assert rect.top() > input_rect.bottom(), (
                f"{name}键被输入区盖住了：{rect} vs {input_rect}")
        # 真按一下：忙时按发送 = 插话（不是新回合），按停止 = 停止这一轮
        assert panel.send_enabled() is True
        before = len(service.sent)
        panel.send_button.click()
        app.processEvents()
        assert len(service.sent) == before, "忙时按发送不许派发第二条回合"
        panel.stop_button.click()
        app.processEvents()
        assert panel.state_text().startswith("正在停止"), (
            "停止是异步的：先报「正在停止」，终态到了才收键")
        service.stopped.emit(rid)
        _pump_deferred()
        assert panel.stop_button.isHidden(), "终态之后停止键才收起来"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_an_input_method_preedit_never_sends_on_enter(tmp_path):
    """A2：输入法组合态下按 Enter 不许发送（提交候选是输入法的事）。

    真实输入法（微软拼音/搜狗）没法在离屏环境里跑，但**组合态**在 Qt 侧只有一个
    入口：`QInputMethodEvent` 的 preedit 串（Windows QPA 把 WM_IME_* 翻译成它）。
    这里就走这条真实事件通道，而且刻意让输入区**已经有字**：只有"有字 + 正在组词"
    才暴露真问题——那时 Enter 属于输入法（选词/上屏），拿它发送就是把半句话发出去。
    """
    from PySide6.QtGui import QInputMethodEvent
    from PySide6.QtTest import QTest as _QTest

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        panel.set_input_text("把下载文件夹")
        panel.input.setFocus()
        app.processEvents()
        assert panel.send_enabled() is True

        preedit = QInputMethodEvent("zhengli", [])
        QApplication.sendEvent(panel.input, preedit)
        app.processEvents()
        cursor = panel.input.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        panel.input.setTextCursor(cursor)
        _QTest.keyClick(panel.input, Qt.Key.Key_Return)
        app.processEvents()
        assert service.sent == [], "组合态里按 Enter 只该提交候选，不许把半句话发出去"
        assert panel.input_text().strip() == "把下载文件夹", panel.input_text()

        # 组合结束（提交）：preedit 清空，Enter 恢复发送
        commit = QInputMethodEvent("", [])
        commit.setCommitString("的截图")
        QApplication.sendEvent(panel.input, commit)
        app.processEvents()
        assert "把下载文件夹" in panel.input_text(), panel.input_text()
        _QTest.keyClick(panel.input, Qt.Key.Key_Return)
        _pump_deferred()
        assert len(service.sent) == 1, "组合结束后 Enter 仍是发送"
        assert panel.input_text() == ""
        rid = service.sent[-1][2]
        service.stopped.emit(rid)
        _pump_deferred()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ================================================== A3：左引文 / 复制原文 / 不折回 / 上翻
def test_a3_a_user_message_is_a_right_aligned_soft_bubble(tmp_path):
    """结构回接：用户消息是**右对齐软气泡**——行里先弹性、后气泡，四角同一档圆角。

    被改写的旧断言（A3）：`user.alignment() == "left"` + "行里先放引文再放弹性" +
    内边距里含 3px 竖线那笔账。侧栏回接这一版把用户消息恢复成右对齐软气泡（`PRIMARY_SOFT`
    底、无竖线），所以这三条一起翻过来；判据强度不变：仍然是**几何 + 结构 + 可读文案**。
    """
    from pet.assistant import cards as cards_mod
    from pet.assistant import theme as theme_mod

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        rid = _send(panel, service, "帮我看看下载文件夹")
        service.finished.emit(rid, "看完了")
        _pump_deferred()
        user, assistant = panel._bubbles[0], panel._bubbles[1]

        assert user.alignment() == "right", "用户消息是右对齐软气泡"
        assert assistant.alignment() == "left"
        # 行内次序：用户那一格先弹性、后气泡（左对齐的旧版反过来）
        assert user._row.itemAt(0).widget() is user.surface
        assert user.user_brief_label.text() == "目标"
        # 助手外格只有完整阅读列；头像与身份住在回合头内部。
        assert assistant._row.itemAt(0).widget() is assistant.turn_anchor
        assert assistant._row.itemAt(1).widget() is assistant.surface
        assert assistant.turn_header.isVisibleTo(assistant)
        assert assistant.avatar.parentWidget() is assistant.turn_header
        # 不显示可见的「你」：整格里找不到写着"你"的标签
        from PySide6.QtWidgets import QLabel as _QLabel

        said = [label.text() for label in user.findChildren(_QLabel) if label.text()]
        assert "你" not in said, said
        # 内边距左右对称（没有竖线要补），上下仍是 10
        margins = user._layout.contentsMargins()
        assert cards_mod.QUOTE_PAD_LEFT == 14
        assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (
            cards_mod.QUOTE_PAD_LEFT, 10, cards_mod.QUOTE_PAD_RIGHT, 10)
        # 气泡右缘贴住内容轴右缘（不是浮在中间）
        viewport = panel.conversation.viewport()
        right = user.surface.mapTo(viewport, QPoint(0, 0)).x() + user.surface.width()
        expected = viewport.width() - panel.conversation_layout.contentsMargins().right()
        assert right == expected - 8, (right, expected)
        # 12px 是头像与正文之间的间隙（宽度账里要扣掉它）
        assert theme_mod.MESSAGE_AVATAR_GAP == 12
        assert assistant._row.spacing() == theme_mod.MESSAGE_AVATAR_GAP
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_workspace_pill_reserves_text_rasterization_slack(tmp_path):
    panel, _service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel.refresh_status()
        app.processEvents()
        fit = panel.workspace_menu.header_fit
        full_text = fit.names[0]
        button = panel.workspace_button
        padding = fit._padding(button)
        advance = button.fontMetrics().horizontalAdvance(full_text)
        assert button.maximumWidth() == padding + advance
        button.devicePixelRatioF = lambda: 1.25
        fit.fit()
        assert button.maximumWidth() == padding + advance + 2
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a3_the_role_caps_follow_the_content_column():
    """A3 改写：角色宽度上限不再是"用户 500 / 助手 600"，而是从**内容列**推出来的。

    被改写的既有断言：`user.width_cap() == USER_MAX_WIDTH == 500`、
    `assistant.width_cap() == ASSISTANT_MAX_WIDTH == 600`（`test_assistant_panel.py`
    与 `test_body_text_uses_600_px_cap_and_readable_secondary_ink` 两处）。
    新断言：用户上限 640；助手正文与内容列同宽 760。
    理由：助手头像已经归入回合头，不再从正文额外扣一条头像栏；两格仍由同一内容轴约束。
    """
    from pet.assistant import cards as cards_mod
    from pet.assistant import theme as theme_mod

    assert theme_mod.CONTENT_COLUMN_MAX == 960
    assert cards_mod.USER_MAX_WIDTH == theme_mod.USER_MAX_WIDTH == 960
    assert cards_mod.ASSISTANT_MAX_WIDTH == theme_mod.ASSISTANT_MAX_WIDTH == 960
    assert cards_mod.ASSISTANT_MAX_WIDTH == theme_mod.CONTENT_COLUMN_MAX

    user = cards_mod.AssistantBubble(cards_mod.ROLE_USER, "一句话")
    assistant = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "一句话")
    try:
        user.apply_available_width(2000)
        assistant.apply_available_width(2000)
        assert user.surface.maximumWidth() == 960, "引文吃满用户上限"
        assert assistant.surface.maximumWidth() + cards_mod.conversation_visual.turn_anchor_allowance(assistant) == 960
    finally:
        user.deleteLater()
        assistant.deleteLater()


def test_a3_the_successful_copy_takes_the_answer_text():
    """A3：成功的「复制结论」复制**回答原文**；失败/停下仍是结论+未改动+技术详情。

    既有的 `test_b4_the_card_menu_only_lists_entries_with_a_real_backend` 在**失败态**
    下触发「复制结论」，那一条仍然成立（失败/停下保留 `details_text()` 路径），所以
    不用改；真正改掉的是成功轮：原来 `copy_conclusion()` 无条件 `details_text()`，
    成功轮没有结论行，于是"复制结论"复制到的是一句"文件没有被改动"或空串。
    """
    from PySide6.QtGui import QGuiApplication

    from pet.assistant import cards as cards_mod

    done = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "回答的原文在这里。")
    try:
        done.add_step("📁 看完目录 下载（42 项）")
        done.finish("回答的原文在这里。")
        assert done.copy_target() == "回答的原文在这里。", "成功轮复制原文"
        assert done.copy_conclusion() is True
        assert QGuiApplication.clipboard().text() == "回答的原文在这里。"
        # 半途（流式）也有原文可复制——菜单在这一态本来就是可见的
        done.set_state(cards_mod.STATE_STREAMING)
        assert done.copy_target() == "回答的原文在这里。"
        # 失败/停下：没有原文可复制，走原来那份详情
        done.fail("模型服务说额度不够")
        assert done.copy_target() == done.details_text()
        assert "额度" in done.copy_target() and "文件没有被改动" in done.copy_target()
        assert done.copy_details() == done.details_text()
    finally:
        done.deleteLater()


def test_a3_a_manually_expanded_step_list_is_not_folded_by_the_terminal_state():
    """A3：终态第一次自动收起可以保留；**用户展开过之后，系统不许再折回去**。

    这条是"系统反向改用户意图"的正面判据：`finish()`/`fail()`/迟到的增量都会走
    `StepBar.collapse()`，而它过去只看 `_collapsed`，于是在用户刚展开的那一秒
    把他按回去。
    """
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.add_step("✍️ 写完 归档清单.md")
        bubble.finish("做完了")
        assert bubble.steps.collapsed(), "用户还没表达过意图：终态第一次收起仍然可以"

        bubble.steps.toggle.click()
        app.processEvents()
        assert not bubble.steps.collapsed()
        # 迟到的终态回调（增量路径上的 thinking.finish/steps.collapse 同一条）
        bubble.finish("做完了，再补一句")
        app.processEvents()
        assert not bubble.steps.collapsed(), "终态把用户刚展开的步骤折回去了"
        assert len([row for row in bubble.steps._rows if not row.isHidden()]) == 2
    finally:
        bubble.deleteLater()


def test_a3_a_user_collapsed_step_list_is_not_forced_open_by_a_new_step():
    """A3：用户自己收起的步骤，**新到的步骤不许把它弹开**（`add_line` 过去会强制 expand）。

    H0-F10 之后默认就是收起的，所以"用户亲手收起"要先展开再收起——这才是一次真实的
    表态；判据不变：新步骤不许把这块重新弹开。
    """
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.steps.toggle.click()          # 用户展开
        app.processEvents()
        bubble.steps.toggle.click()          # 用户收起（这才是表态）
        app.processEvents()
        assert bubble.steps.collapsed()
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        app.processEvents()
        assert bubble.steps.collapsed(), "系统反向改用户意图"
        # 还在跑的那一行会让摘要带上「· 进行中」（F10：收起之后"还在跑"也不能被收走），
        # 步数仍然如实（2 步 = 两条播报合并后的两步）。
        assert bubble.steps.summary_text().startswith("2 步"), bubble.steps.summary_text()
        assert "进行中" in bubble.steps.summary_text(), bubble.steps.summary_text()
    finally:
        bubble.deleteLater()


def test_a3_a_manually_expanded_thinking_panel_is_not_folded_by_the_next_delta(tmp_path):
    """A3：用户手动展开的思考面板，不被 `_on_delta` 的 `thinking.finish()` 折回去。

    默认行为不变：用户没动过手时，正文一开始流式就把思考收成一行摘要（那是产品要的）。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "先想想")
        service.activity.emit(rid, "reasoning", "我先读一下目录再回答。")
        assert _pump_until(lambda: not _last_bubble(panel).thinking.toggle.isHidden())
        bubble = _last_bubble(panel)
        assert bubble.thinking.body.isHidden(), "有思考内容时默认收起"

        bubble.thinking.toggle.click()
        app.processEvents()
        assert not bubble.thinking.body.isHidden(), "本轮可以单独展开"

        panel._on_delta(rid, "正文开始输出。")
        _pump_deferred()
        assert not bubble.thinking.body.isHidden(), "增量把用户刚展开的思考折回去了"
        title = bubble.thinking.toggle.text()
        assert "思考中" not in title, f"正文已经在流式了，标题不许再说还在思考：{title}"

        # 反过来：用户没动过手，正文开始流式时思考照样收成一行
        service.finished.emit(rid, "想完了。")
        _pump_deferred()
        rid2 = _send(panel, service, "再想一次")
        service.activity.emit(rid2, "reasoning", "再想一遍。")
        assert _pump_until(lambda: not _last_bubble(panel).thinking.toggle.isHidden())
        second = _last_bubble(panel)
        assert second.thinking.body.isHidden(), "上一轮展开不能影响新一轮"
        panel._on_delta(rid2, "正文。")
        _pump_deferred()
        assert second.thinking.body.isHidden(), "没有用户意图时，这条自动收起必须保留"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a3_a_failed_turn_keeps_its_steps_visible():
    """A3：失败时步骤**保持可见**（`fail()` 过去会 `collapse()`）。

    "失败零步骤时不伪造摘要"这条既有行为仍然保留（同一条用例的后半段）。
    """
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("📁 看完目录 下载（42 项）")
        bubble.add_step("🖥️ 正在跑一条命令：pytest -q")
        bubble.fail("provider 返回 429：当前额度不足")
        assert not bubble.steps.collapsed(), "失败的一轮要把现场留在屏上"
        kinds = [row.property("kind") for row in bubble.steps._rows]
        assert cards_mod.STEP_FAILED not in kinds, "运行态已有短原因，不再追加失败步骤"
        assert cards_mod.STEP_RUNNING not in kinds, "终态后不再假装还在跑"
        rows = [row for row in bubble.steps._rows if not row.isHidden()]
        assert len(rows) == 2, "两步真实现场都要看得见"

        empty = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
        try:
            empty.fail("额度不够")
            assert empty.steps.isHidden() and empty.steps.toggle.isHidden(), (
                "一步都没跑时不许伪造一个假摘要")
            assert empty.head is None
        finally:
            empty.deleteLater()
    finally:
        bubble.deleteLater()


def test_a3_a_step_waiting_for_authorization_is_never_folded_away():
    """A3：正在等用户授权的那一步**默认可见**——系统不许把它收进「N 步 ›」。"""
    from pet.assistant import cards as cards_mod

    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    try:
        bubble.add_step("🖥️ 正在跑一条命令：exec_shell")
        bubble.mark_awaiting_authorization(True)
        assert bubble.steps.holds_open() is True
        bubble.finish("我等你点允许。")
        assert not bubble.steps.collapsed(), "等授权的一步被折没了，用户看不到要批准哪一条"
        # 授权有了结果（快照换到下一个状态）之后，系统仍然可以按常规收起
        bubble.mark_awaiting_authorization(False)
        assert bubble.steps.holds_open() is False
        bubble.steps.collapse()
        assert bubble.steps.collapsed()
    finally:
        bubble.deleteLater()


def test_a3_a_pending_confirmation_on_the_exec_bus_holds_the_steps_open(tmp_path):
    """A3 活性守卫：`mark_awaiting_authorization` 不是死开关——执行快照真的能推动它。

    顺带对拍一次字面量：面板不 import 执行层，镜像的 `AWAITING_AUTHORIZATION`
    必须与协调器的 `PENDING_CONFIRM` 逐字一致（否则这条守卫守的是一个过期字符串）。
    """
    from pet.agent_exec import coordinator as coordinator_module
    from pet.chat.agent_exec_tool import CardSnapshot
    from pet.chat.exec_card import card_bus

    assert asst_cards.AWAITING_AUTHORIZATION == coordinator_module.PENDING_CONFIRM
    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service, "跑一下测试")
        service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：exec_shell")
        app.processEvents()
        bubble = _last_bubble(panel)
        assert bubble.steps.holds_open() is False

        card_bus().signal.emit(CardSnapshot(
            request_id="", recipe_id="py_pytest", status="pending_confirm",
            session_id=panel.current_session_id(), turn_uid="t-1"))
        assert _pump_until(lambda: bubble.steps.holds_open()), "等待确认的快照没能推动这一步"

        service.finished.emit(rid, "好了")
        _pump_deferred()
        assert not bubble.steps.collapsed(), "等授权的步骤被终态收走了"

        card_bus().signal.emit(CardSnapshot(
            request_id="req-1", recipe_id="py_pytest", status="completed",
            session_id=panel.current_session_id(), turn_uid="t-1"))
        assert _pump_until(lambda: not bubble.steps.holds_open())
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a3_a_fine_grained_wheel_detaches_follow_before_the_next_delta(tmp_path):
    """A3：上翻根因回归——细粒度滚轮一格只走几像素时，跟随必须**立刻**解除。

    旧的判据是「离底 ≤4px 就算贴底」。真实设备（高精度滚轮 / 触控板 / 把一格拆成
    小增量的驱动）一步只走 2–4px，于是每一步都还落在"贴底"区间里，下一次增量
    （≤80ms 一批）再 `setValue(maximum())` 把人拽回去——整段手势净位移 **0px**，
    用户看到的就是"我往上滚了，但内容一直在最底下"。
    """
    from PySide6.QtGui import QWheelEvent

    panel, service, _ = _scrollable_panel(tmp_path)
    try:
        _wait_scrollable(panel)
        bar = panel.conversation.verticalScrollBar()
        rid = _send(panel, service)
        _pump_deferred()
        bar.setValue(bar.maximum())
        app.processEvents()
        assert panel._stick_to_bottom is True

        viewport = panel.conversation.viewport()
        centre = viewport.rect().center()
        before = bar.value()
        path = []
        for _ in range(8):
            event = QWheelEvent(
                QPointF(centre), QPointF(viewport.mapToGlobal(centre)),
                QPoint(0, 0), QPoint(0, 8),        # 角量 8 ≈ 一格只走 2–3px
                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(viewport, event)
            app.processEvents()
            assert panel._stick_to_bottom is False, "一步的上移也是一次上翻意图"
            panel._on_delta(rid, "正文还在不断输出。" * 6)
            _pump_deferred()
            path.append(bar.value())
        # 视口方向：每一步都只往上（值单调不增），整段手势净上移 > 0
        assert path == sorted(path, reverse=True), f"视口被增量拽回去了：{path}"
        assert path[-1] < before, f"整段手势净位移为零（{before} → {path[-1]}）"
        assert bar.value() == path[-1], "增量到达后视口不许动"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a3_a_pixel_delta_wheel_still_scrolls_the_conversation(tmp_path):
    """A3：像素增量滚轮（触控板一类）过去被整条丢掉——视口一动不动。

    `QScrollArea` 只认 `angleDelta`，`pixelDelta`-only 的事件在它那里是空操作；
    于是这类设备上"往上滚"完全没有效果，而流式又把视口按在底部。
    """
    from PySide6.QtGui import QWheelEvent

    panel, service, _ = _scrollable_panel(tmp_path)
    try:
        _wait_scrollable(panel)
        bar = panel.conversation.verticalScrollBar()
        bar.setValue(bar.maximum())
        app.processEvents()
        viewport = panel.conversation.viewport()
        centre = viewport.rect().center()
        before = bar.value()
        for _ in range(4):
            event = QWheelEvent(
                QPointF(centre), QPointF(viewport.mapToGlobal(centre)),
                QPoint(0, 12), QPoint(0, 0),      # 只有像素增量，没有角量
                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(viewport, event)
            app.processEvents()
        assert bar.value() == before - 48, f"像素增量没把视口滚起来（{before} → {bar.value()}）"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- A6 异常与恢复的落点
#
# 四类事实（保存失败 / 补充未生效 / 压缩失败·暂停 / 恢复可继续·不可继续）必须各自有
# 一个**明确落点**，而且这个落点不许被下一轮的「正在处理…/完成」吞掉。三条反例同时
# 钉住：① 异常之后界面不许只剩寻常「已完成/就绪」形态；② 同一件事不许在多个位置吐
# 两份**不同**措辞；③ 措辞只许来自 `pet/assistant/terminal_report.py` 那张表。


def _problem_line(panel) -> str:
    """持久问题行此刻的原文（附件 / 草稿 / 保存 / 补充 / 恢复都挂在这一行上）。"""
    return panel.attachment_notice_text()


def _visible_anomaly(panel) -> str:
    """一条异常事实在**主面上**的可见原文：状态行 + 持久问题行都算看得见。"""
    return f"{panel.state_text()}\n{_problem_line(panel)}"


def _settle_delivery(panel, budget: float = 10.0) -> None:
    """等交付写盘屏障结算：状态行要等磁盘确认之后才说「完成」（之前是"正在保存"）。"""
    assert _pump_until(lambda: not panel._delivery_barriers, budget), panel.state_text()


def _finish_turn(panel, service, text, answer="办好了"):
    rid = _send(panel, service, text)
    _note_generation_done(panel)
    service.finished.emit(rid, answer)
    assert _pump_until(lambda: not panel._busy), "这一轮没有收口"
    return rid


def _reject_reply_writes(panel):
    """让**回复**那条落盘被存储层明确拒绝（用户那句照常写进去）。

    真实失败点就在这里：回合已经跑完、回复要落盘时才失败。用户消息那次拒绝走的是
    另一条路径（`_dispatch_turn` 直接中止，不会有"回复没落盘"这件事）。
    """
    original = panel.store.append_messages_with_status
    writes = []

    def reject_the_reply(session, messages, **options):
        writes.append(len(messages))
        if len(writes) == 1:
            return original(session, messages, **options)
        return session, [], False

    panel.store.append_messages_with_status = reject_the_reply
    return writes


def test_a6_a_save_failure_is_not_swallowed_by_the_next_turns_completion(tmp_path):
    """保存失败（会话写不进去）→ 下一轮说「完成」时，这句事实不许消失。

    实测反例（A6 探针 1b）：写盘被拒那一刻状态行是「保存失败 · 窗口已保留」，可用户
    再问一句、那一轮正常结束之后，状态行被「完成」覆盖，`_delivery_save_failed` 也在
    `_dispatch_turn` 里被清零——整块屏幕上再也没有一句话说"上一轮的回答没落盘"。
    """
    from pet.assistant import terminal_report as report_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        _reject_reply_writes(panel)
        _finish_turn(panel, service, "第一件事")
        assert report_mod.SAVE_FAILED_STATE in _visible_anomaly(panel), (
            f"写盘被拒之后主面上没有这句：{_visible_anomaly(panel)!r}")

        del panel.store.append_messages_with_status
        _finish_turn(panel, service, "第二件事", "也办好了")

        _settle_delivery(panel)
        assert panel.state_text() == "完成", panel.state_text()
        assert report_mod.SAVE_FAILED_STATE in _problem_line(panel), (
            f"「保存失败」被下一轮的完成吞掉了：{_problem_line(panel)!r}")
        assert panel.attachment_notice_is_persistent() is True, (
            "保存失败是用户要动手确认的问题，不许自己消失")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a6_the_save_failure_sentence_comes_from_the_one_table(tmp_path):
    """反例 ③：保存失败只有一句话，状态行与持久问题行取的是同一个常量。"""
    from pet.assistant import terminal_report as report_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        _reject_reply_writes(panel)
        _finish_turn(panel, service, "第一件事")
        assert panel.state_text() == report_mod.SAVE_FAILED_STATE, panel.state_text()

        del panel.store.append_messages_with_status
        _finish_turn(panel, service, "第二件事", "也办好了")
        assert _problem_line(panel) == report_mod.SAVE_FAILED_STATE, (
            f"问题行另写了一句：{_problem_line(panel)!r}")
        assert report_mod.SAVE_FAILED_STATE == "保存失败 · 窗口已保留"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a6_a_retained_supplement_says_one_sentence_everywhere(tmp_path):
    """补充未生效：停止 / 失败 / 迟到的三条路只许说同一句话，且下一轮不许吞掉它。

    实测反例（A6 探针 2b/2c）：停止那一刻状态行是「已停下 · 补充未生效（已保留）」，
    终止报告表里 `REASON_AWAITING_USER` 又写着「已保留 · N 条补充未生效（需要你决定）」，
    失败路径还有第三种「N 条补充已保留」；再下一轮正常完成，三句一起消失。
    """
    from pet.assistant import terminal_report as report_mod
    from pet.assistant import turn_journal as journal_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "先做第一件")
        panel.set_input_text("补充一句")
        # W9-UX §4：忙时按 Enter 默认是**排队**；插话改成显式（Ctrl+Enter）。本用例讲的
        # 是"补充没生效"那三句措辞，所以走插话那一条路。
        panel.send_message(steer=True)
        app.processEvents()
        assert panel.steering_pending() == 1, "这条补充没有进队列"
        service.stopped.emit(rid)
        assert _pump_until(lambda: not panel._busy), "停止没有收口"

        sentence = report_mod.supplements_retained_state(1)
        assert sentence in _visible_anomaly(panel), _visible_anomaly(panel)
        # 终止报告表里"待用户确认"那一格就是这同一句，不是第二种说法
        assert report_mod.state_text_for(journal_mod.REASON_AWAITING_USER, pending=1) == sentence

        _finish_turn(panel, service, "再问一件", "好了")
        _settle_delivery(panel)
        assert panel.state_text() == "完成", panel.state_text()
        assert sentence in _problem_line(panel), (
            f"补充没发出去这件事被下一轮吞掉了：{_problem_line(panel)!r}")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a6_a_failed_turn_uses_the_same_supplement_sentence(tmp_path):
    """失败路径与停止路径同一句话（旧版这里是第三种「N 条补充已保留」）。"""
    from pet.assistant import terminal_report as report_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "先做第一件")
        panel.set_input_text("补充一句")
        panel.send_message(steer=True)        # 忙时插话（W9-UX §4：显式入口）
        app.processEvents()
        assert panel.steering_pending() == 1
        service.error.emit(rid, "网络断了")
        assert _pump_until(lambda: not panel._busy), "失败没有收口"

        assert report_mod.supplements_retained_state(1) in _visible_anomaly(panel), (
            _visible_anomaly(panel))
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a6_a_compaction_poll_that_gives_up_stops_claiming_it_is_compressing(tmp_path):
    """压缩失败不许被一句过期的「正在压缩较早的对话…」顶掉。

    轮询有界（`_COMPACTION_POLL_TICKS`），到点就停表——旧版停表时**一个字都不改**，
    于是屏上一直写着"正在压缩"，而真源早已是 `failed`。压缩失败/暂停因此没有落点。
    """
    from pet.assistant import terminal_report as report_mod
    from pet.chat import compaction as compaction_mod

    panel, _service, _cfg = _panel(tmp_path)
    try:
        session_id = panel.current_session_id()
        compaction_mod._states[session_id] = compaction_mod.CompactionState(
            state="inflight", omitted_messages=40, omitted_chars=4000)
        panel.refresh_compaction(session_id)
        assert "正在压缩" in panel.compaction_text(), panel.compaction_text()

        compaction_mod._states[session_id] = compaction_mod.CompactionState(
            state="failed", outcome="failed", failure="TimeoutError",
            omitted_messages=40, omitted_chars=4000)
        panel._compaction_ticks = asst_panel._COMPACTION_POLL_TICKS
        panel._poll_compaction()

        assert panel.compaction_text() == report_mod.COMPACTION_FAILED_STATE, (
            f"轮询放弃了，屏上还写着旧话：{panel.compaction_text()!r}")
        assert panel.compaction_label.property("state") == "failed"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a6_a_compaction_anomaly_survives_a_normal_turn_and_a_session_switch(tmp_path):
    """压缩失败/暂停是**活的读数**：正常回合结束、换会话回来都还得在。"""
    from pet.assistant import terminal_report as report_mod
    from pet.chat import compaction as compaction_mod

    panel, service, _cfg = _panel(tmp_path)
    try:
        session_id = panel.current_session_id()
        compaction_mod._states[session_id] = compaction_mod.CompactionState(
            state="failed", outcome="failed", failure="TimeoutError",
            failure_streak=compaction_mod.FAILURE_STREAK_LIMIT)
        panel.refresh_compaction(session_id)
        assert panel.compaction_text() == report_mod.COMPACTION_PAUSED_STATE

        _finish_turn(panel, service, "再问一件", "好了")
        _settle_delivery(panel)
        assert panel.state_text() == "完成", panel.state_text()
        assert panel.compaction_text() == report_mod.COMPACTION_PAUSED_STATE, (
            f"压缩暂停被这一轮的完成吞掉了：{panel.compaction_text()!r}")

        panel.new_session()
        panel.select_session(session_id)
        assert panel.compaction_text() == report_mod.COMPACTION_PAUSED_STATE, (
            f"换回这条会话之后压缩暂停不见了：{panel.compaction_text()!r}")
        assert panel.compaction_label.property("state") == "failed"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a6_a_busy_scan_does_not_lose_the_recovery_entry(tmp_path):
    """恢复可继续要有入口：忙时扫不到的那张卡，忙完必须补上。

    旧版 `_refresh_recovery_card()` 在 `self._busy` 时直接 return，而这之后**没有任何
    地方再扫一次**——于是"这一轮没做完"的入口要等到换会话/重开才出现。
    """
    from tests.test_assistant_recovery_panel import _crashed_turn

    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "占住这一轮")
        assert panel._busy is True
        _crashed_turn(cfg, panel.session, unknown=1, done=0, turn_id="a6-crashed")
        panel._refresh_recovery_card()          # 忙：不弹卡（不许打断正在跑的回合）
        assert panel.recovery_card is None

        service.finished.emit(rid, "好了")
        assert _pump_until(lambda: panel.recovery_card is not None, budget=5.0), (
            "忙完之后恢复入口丢了：这一轮没做完，屏上却没有「继续这一轮」")
        assert panel.recovery_card.continue_button.isEnabled() is True
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a6_a_recovery_scan_that_cannot_run_is_not_silent(tmp_path):
    """恢复读不出来时不许一声不响：主面必须说"这一次判断不了"。

    `load_recovery()` 抛异常时旧版只 `log.exception` 然后 return——恢复卡没有、状态行
    没有、提示条没有，用户看到的是一个完全正常的窗口。
    """
    from pet.assistant import terminal_report as report_mod
    from pet.assistant import turn_journal as journal_mod

    panel, _service, _cfg = _panel(tmp_path)
    original = journal_mod.load_recovery
    try:
        def boom(*_args, **_kwargs):
            raise OSError("journal dir unreadable")

        journal_mod.load_recovery = boom
        panel._refresh_recovery_card()
        assert panel.recovery_card is None
        assert panel.attachment_notice_is_persistent() is True, "恢复失败必须持续可见"
        assert report_mod.RECOVERY_CHECK_FAILED_STATE in _problem_line(panel), (
            f"恢复扫描失败没有说话：{_problem_line(panel)!r}")
        assert "完成" not in _problem_line(panel), "不许把读不出来说成已经处理好"

        journal_mod.load_recovery = original
        panel._refresh_recovery_card()      # 这一次读得出来（没有待恢复回合）
        assert report_mod.RECOVERY_CHECK_FAILED_STATE not in _problem_line(panel), (
            "读得出来之后那条'判断不了'必须撤掉")
    finally:
        journal_mod.load_recovery = original
        panel.deleteLater()
        _pump_deferred()


def test_a6_the_recovery_card_is_the_landing_for_continue_and_for_blocked(tmp_path):
    """恢复的两个落点都在卡上：可继续有入口，不可继续时也说清为什么、还能做什么。"""
    from pet.assistant import turn_journal as journal_mod
    from tests.test_assistant_recovery_panel import _crashed_turn, _user_turn

    cfg = Config(base=tmp_path / "ok")
    session, _message = _user_turn(cfg)
    _crashed_turn(cfg, session, unknown=1, done=1)
    panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
    try:
        card = panel.recovery_card
        assert card is not None, "崩溃之后重开必须看到恢复卡"
        assert card.continue_button.isEnabled() is True, "可继续时「继续这一轮」必须是活的"
        assert card.retry_button.isEnabled() is True
        assert card.abandon_button.isEnabled() is True

        _finish_turn(panel, panel.service, "顺手问一句", "好了")
        assert panel.recovery_card is not None, "一张普通回合的完成把恢复入口吞掉了"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()

    broken = Config(base=tmp_path / "bad")
    session, _message = _user_turn(broken)
    journal = _crashed_turn(broken, session, unknown=1, done=1)
    path = journal_mod.journal_path(broken, session.session_id, journal.turn_id)
    assert path is not None
    path.write_text("{ 这不是 json", encoding="utf-8")
    panel = asst_panel.AssistantPanel(broken, service=_FakeService())
    try:
        card = panel.recovery_card
        assert card is not None, "记录损坏也必须有一张卡（不许静默当成没有）"
        assert card.continue_button.isEnabled() is False, "记录不完整时不许宣称可继续"
        assert card.continue_button.toolTip().strip(), "禁用的按钮必须说原因"
        assert "不可读" in card.text(), card.text()
        assert card.retry_button.isEnabled() is True, "不可继续也要留一条出路"
        assert card.abandon_button.isEnabled() is True
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a6_a_draft_failure_is_not_swallowed_by_a_later_state_line(tmp_path):
    """保存失败的另一半（草稿写盘失败）同样不许被「完成」这类常态文案顶掉。"""
    from pet.assistant import terminal_report as report_mod

    panel, _service, _cfg = _panel(tmp_path)
    try:
        def boom(*_args, **_kwargs):
            raise OSError("disk full")

        panel._draft_store().write = boom
        panel.set_input_text("打了一半的字")
        assert panel._stash_draft() is False
        assert report_mod.DRAFT_FAILED_STATE in _problem_line(panel), _problem_line(panel)

        panel._set_state("完成")
        assert report_mod.DRAFT_FAILED_STATE in _problem_line(panel), (
            f"草稿写盘失败被状态行吞掉了：{_problem_line(panel)!r}")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a6_the_three_draft_failure_sentences_keep_their_shape():
    """三条草稿失败句的骨架逐字钉住：（意外错误）/ 无括注 /（上一条会话），detail 同源。

    为什么需要这一条：这三处原来各拼一份，罩着它们的只有"问题行里含
    `DRAFT_FAILED_STATE`"那条弱断言——括注或冒号后那句被改掉时，用户看到的仍以
    「草稿没能保存」开头，测试不会响。现在句子骨架只有一个出处（
    `terminal_report._draft_failed_line`），这条用例把那个出处的产物钉死。
    """
    from pet.assistant import terminal_report as report_mod

    assert report_mod.draft_failed_unexpected_text() == (
        "草稿没能保存（意外错误）：输入区的内容还在，但关窗后不会留下",
        report_mod.DRAFT_FAILED_DETAIL)
    assert report_mod.draft_failed_text("磁盘满了") == (
        "草稿没能保存：磁盘满了", report_mod.DRAFT_FAILED_DETAIL)
    # 没有原因：只说状态，不许接一个空冒号。
    assert report_mod.draft_failed_text() == (
        report_mod.DRAFT_FAILED_STATE, report_mod.DRAFT_FAILED_DETAIL)
    assert report_mod.draft_failed_text(" ") == (
        "草稿没能保存： ", report_mod.DRAFT_FAILED_DETAIL)
    assert report_mod.draft_failed_leftover_text("存草稿时出现意外错误") == (
        "草稿没能保存（上一条会话）：存草稿时出现意外错误",
        report_mod.DRAFT_FAILED_DETAIL)


# ------------------------------------------------ ops5.5 复审尾巴（2026-11-01）
def test_a_long_header_title_keeps_the_whole_title_instead_of_a_hard_28_char_cut(tmp_path):
    """P2（ops5.5 复审尾巴）：细头标题不许再**硬截 28 字**。

    改前：`session_title()` 在 `TITLE_CHARS=28` 一刀切，38 字的名字进顶栏只剩前 28 字，
    而且因为"被截后的字刚好放得下"，省略号与 tooltip 都不出现——用户既看不到省的是
    什么，也没有任何地方能读到全名。省略本来就有专门的一条路（`chrome.fit_header_title`
    按可用宽度 `ElideRight` + 全文进 tooltip），硬截是它的第二份、且互相打架的实现。

    判据：`header_title()` 给完整原文；窄窗屏上是**省略**（`…`）而不是 28 字截断；
    全文在 tooltip。

    2026-11-11 D3.3：细头只在**用户给会话起过名字**时才有字（不再复述用户首句），所以
    这条用例改成"给这条会话起一个 38 字的长名字"——省略与 tooltip 的判据一字未改。
    """
    panel, service, _cfg = _panel(tmp_path)
    long_title = "把下载文件夹里的截图按月份归档并生成一份清单备用再顺手写一份说明文档给同事看"
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        rid = _send(panel, service, long_title)
        service.finished.emit(rid, "好了")
        _pump_deferred()
        assert panel.rename_session(panel.current_session_id(), long_title) is True
        panel._sync_header_title()
        app.processEvents()
        assert len(long_title) > asst_panel.TITLE_CHARS, "这条用例的前提是标题比硬上限长"
        assert panel.header_title() == long_title, (
            f"细头标题只剩 {len(panel.header_title())} 字：完整标题被硬截了")
        assert panel.title_label.toolTip() in ("", long_title)
        for width, height in ((860, 580), (940, 680)):
            panel.resize(width, height)
            app.processEvents()
            shown = panel.title_label.text()
            assert shown.endswith("…"), (width, shown)
            assert panel.title_label.toolTip() == long_title, (
                width, "省掉的全文必须在 tooltip 里")
            assert not long_title.endswith(shown), (
                width, "屏上的是省略号版本，不是原文前缀")
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_auxiliary_pages_do_not_borrow_the_conversation_title(tmp_path):
    """辅助页标题只认自己那一份页头；分类名**不再**在设置页里说两遍（2026-11-26）。

    改前设置页把面板页头整个接管了：面板那份标题被 `hide()`，页内另写一枚分类标题，
    于是「模型」一页里出现两次（左列选中项 + 页内标题），而两张辅助页的页头是两个实现
    （32 对 56、字号 13 对 12、分隔线一个有、一个没有）。

    现在的判据：页标题**恒为该页自己的名字**（`PAGE_TITLES`），切分类不动它；页内那枚
    只做二级页面包屑、一级页整条收起；对话页的会话名一个字都不许漏到辅助页上。

    2026-11-22（R0 复审尾巴）：左列分类在鱼群批次里加了「鱼群」一项，这条断言当时
    按**四类**写死因而过期。这里把那个数字改成五类（顺序与 `settings_host.CATEGORIES`
    一致）；2026-11-30 撤掉「后台目标」那一类之后仍是五类。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        rid = _send(panel, service, "整理这周的截图到图片/截图")
        service.finished.emit(rid, "好了")
        _pump_deferred()
        assert panel.rename_session(panel.current_session_id(), "整理这周的截图") is True
        panel._sync_header_title()
        app.processEvents()
        title = panel.header_title()
        assert title == "整理这周的截图"

        panel.open_settings()
        assert panel.current_page() == asst_panel.PAGE_SETTINGS
        host = panel.settings_host
        assert host.category_titles() == ["模型", "对话偏好", "记忆", "鱼群", "高级"]
        chrome = panel._aux_chrome[asst_panel.PAGE_SETTINGS]
        for key in ("models", "exec", "memory", "drawer"):
            host.select(key)
            app.processEvents()
            assert host.current_category() == key
            # 页标题是这一页的名字，不跟着分类走
            assert chrome["title"].text() == asst_panel.PAGE_TITLES[asst_panel.PAGE_SETTINGS]
            assert chrome["title"].isVisible()
            # 一级页上不写分类名（写了就是「模型」第二次出现在同一页里）
            assert not host._subpage_crumb.isVisible()
            assert host._subpage_crumb.text() == ""
            page = panel.settings_page
            assert all(title not in label.text()
                       for label in page.findChildren(QLabel) if label.isVisible())
            assert (panel.header_title(), panel.title_label.text()) == ("", "")

        panel.open_task_log()
        app.processEvents()
        assert panel.current_page() == asst_panel.PAGE_TASK_LOG
        task_title = panel._aux_chrome[asst_panel.PAGE_TASK_LOG]["title"]
        assert task_title.text() == asst_panel.PAGE_TITLES[asst_panel.PAGE_TASK_LOG]
        assert task_title.isVisible()
        assert (panel.header_title(), panel.title_label.text()) == ("", "")

        panel.back_to_conversation()
        app.processEvents()
        assert panel.header_title() == "整理这周的截图", "回对话页标题（用户起的名字）要回来"
        assert panel.title_label.text() == "整理这周的截图"

        # 空会话进辅助页仍然为空（不是"有名字才清"）
        panel.new_session()
        app.processEvents()
        panel.open_settings()
        app.processEvents()
        assert panel.header_title() == "" and panel.title_label.text() == ""
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


@pytest.mark.skipif(sys.platform != "win32", reason="像素或字体度量断言按 Windows 字体基线校准")
def test_the_header_workspace_cell_uses_the_chinese_short_name_and_the_popup_does_not_repeat_it(
        tmp_path):
    """P2（ops5.5 复审尾巴）：工作区那一格写「桌面」，浮层里不再重复同一行。

    改前两处都错在**同一件事的两份实现**上：细头那格用 `Path(write_root).name` 直接取
    目录名 ⇒ 桌面根写成英文「工作区 Desktop」，而 `turn._short_label` 早就把
    `desktop` 归一成「桌面」；浮层里那行"事实"因此与按钮不相等，于是把「工作区 桌面」
    原样再打一遍（按钮说一遍、浮层说一遍）。

    判据：按钮文字 = `turn.workspace_parts()` 的第一段（同一处真值）；浮层事实行 =
    余下的段（没有余下就整行收掉），且事实行里不再以「工作区」开头。
    """
    from pet.assistant import turn as asst_turn

    panel, _service, cfg = _panel(tmp_path)
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(desktop))
        panel.refresh_status()
        app.processEvents()

        facts = asst_turn.workspace_facts(cfg)
        parts = asst_turn.workspace_parts(cfg, facts=facts)
        assert parts[0].endswith("桌面"), parts
        assert panel.workspace_button.text() == parts[0], (
            f"细头那格写的是 {panel.workspace_button.text()!r}，短名归一化被绕过了")
        assert "Desktop" not in panel.workspace_button.text()
        # 去掉重复行**不许**顺带把浮层变窄：路径按下限撑开，真路径要看得全
        need = panel.workspace_path_edit.fontMetrics().horizontalAdvance(str(desktop))
        assert panel.workspace_path_edit.minimumWidth() >= min(420, max(180, need)), (
            panel.workspace_path_edit.minimumWidth(), need)

        fact = panel.workspace_fact_text()
        assert not fact.startswith("工作区 "), (
            f"浮层事实行把按钮那一句又打了一遍：{fact!r}")
        assert fact == " · ".join(parts[1:]), (fact, parts)
        # 浮层本身没打开（父级菜单是隐藏的），所以判的是"自己有没有被收起"
        assert panel.workspace_fact_label.isHidden() is (not fact)

        # 三个根一致时，浮层只剩「位置 + 路径」两行（没有第三行重复）
        cfg.set("chat_agent_fs_roots", [])
        panel.refresh_status()
        app.processEvents()
        if not asst_turn.workspace_facts(cfg).restart_pending:
            assert panel.workspace_fact_text() == "", panel.workspace_fact_text()
            assert panel.workspace_fact_label.isHidden()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ W66 B1-B3（d33 剩余三条）
# 台账 `4.5-NO-OMISSION-LEDGER-2026-11-18.md` §B 的四条（④ 在 `tests/test_assistant_ui_batchb.py`
# 里按状态行几何钉）。用户口径没变：**一切都在「肥鱼助手」这一页里完成，不许再额外弹窗**，
# 所以关窗的二次确认是一张页内确认条，不是 QMessageBox，也不是第二扇窗口。

def _gone_or_hidden(widget) -> bool:
    """这个面板是不是已经不在了/不可见了（被销毁之后不许再读它的方法）。"""
    try:
        return (not shiboken6.isValid(widget)) or (not widget.isVisible())
    except RuntimeError:
        return True


def test_closing_while_busy_asks_in_the_page_before_stopping_the_turn(tmp_path):
    """B1：运行中点关闭**先问一句**（页内确认条），不许直接把正在跑的回合打断。

    改前三步就是全部语义：`close()` → `_hide_while_busy()`（面板隐藏、回合其实还在跑，
    或者按用户设置被停掉）——用户随手一关就把回合和上下文收拾掉了，没有人问过一句。
    改后：面板还在、回合还活着、屏上多一条确认条；选「不关」什么都不动，选「停并关闭」
    才真的停 + 关。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        _send(panel, service, "长任务")
        assert panel.has_live_work() is True, "这一轮得真的在跑，这条用例才有意义"

        panel.close()
        _pump_deferred()
        assert shiboken6.isValid(panel) and panel.isVisible(), "运行中点关闭不许直接关掉"
        assert service.stopped_calls == 0, "还没问过就停下 = 把用户的回合打断了"
        strip = panel.close_confirm
        assert strip.is_open() and strip.isVisible(), "要有一张页内确认条"
        assert strip.window() is panel, "确认条必须在同一个窗口里（不许另开窗口）"
        assert QApplication.activeModalWidget() is None, "不许弹模态框"
        assert strip.cancel_button.text() == "不关"
        assert strip.confirm_button.text() == "停并关闭"

        # 「不关」什么都不动：面板还在、回合还在跑、没有停过
        strip.cancel_button.click()
        _pump_deferred()
        assert panel.isVisible() and panel.has_live_work() and service.stopped_calls == 0
        assert not strip.is_open()

        # 再关一次仍然先问；这次选「停并关闭」→ 停 + 关
        panel.close()
        _pump_deferred()
        assert strip.is_open(), "第二次关窗也要问（不是只问一次）"
        strip.confirm_button.click()
        assert _pump_until(lambda: _gone_or_hidden(panel), 5.0), "确认之后必须真的关掉"
        assert service.stopped_calls >= 1, "「停并关闭」要真的停下这一轮"
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_the_close_confirm_is_reachable_from_every_page(tmp_path):
    """B1：确认条挂在主区**页栈之外**——在设置页上点关闭也必须看得见它。"""
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        _send(panel, service, "长任务")
        panel.open_settings()
        _pump_deferred()

        panel.close()
        _pump_deferred()
        strip = panel.close_confirm
        assert strip.is_open() and strip.isVisible(), "设置页上关窗也要问一句"
        assert strip.mapTo(panel, QPoint(0, 0)).y() >= 0
        assert not panel.page_stack.isAncestorOf(strip), (
            "确认条不能住在某一张页里（换页之后就看不见了）")
        strip.cancel_button.click()
        _pump_deferred()
        assert panel.isVisible() and panel.has_live_work()
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_the_close_confirm_uses_the_same_strip_shape_and_keyboard_semantics(tmp_path):
    """B1：复用 `InlineConfirmStrip` 那套形态——Esc 只收这一次确认，不关窗、不停回合。"""
    from pet.assistant import inline_surface as surface_mod

    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        _send(panel, service, "长任务")
        panel.close()
        _pump_deferred()
        strip = panel.close_confirm
        assert isinstance(strip, surface_mod.InlineConfirmStrip)
        assert strip.objectName() == surface_mod.CONFIRM_STRIP_NAME
        assert strip.text_label.text().strip(), "确认条要自己把话说清"

        QTest.keyClick(strip, Qt.Key.Key_Escape)
        _pump_deferred()
        assert not strip.is_open(), "Esc 只收这一次确认"
        assert panel.isVisible() and panel.has_live_work(), "Esc 不许顺带关窗或停回合"
        assert service.stopped_calls == 0
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a_hidden_panel_that_is_closed_keeps_the_old_idle_path(tmp_path):
    """B1 边界：**看不见**的面板收不到页内确认（没人在看），仍按既有纪律收口。

    这条是防止修复把"隐藏时关窗"也拦下来——那会让 `close()` 永远关不掉一个隐藏窗。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        _send(panel, service, "长任务")
        assert panel.isVisible() is False
        panel.close()
        _pump_deferred()
        assert panel.isHidden(), "隐藏中的关窗照旧只隐藏"
        assert service.stopped_calls == 0, "忙时隐藏不停这一轮（K6B2 口径不变）"
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def _delete_box(rect):
    for kind, box in asst_chrome.rail_row_actions(rect, busy=False):
        if kind == asst_chrome.ACTION_DELETE:
            return box
    raise AssertionError("没有删除键的命中框")


def test_session_row_shows_only_menu_without_hover_and_reveals_delete_on_hover(tmp_path):
    """C 批次：常态只露一枚「更多」；选中/悬停/焦点才露出删除键。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息")])
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        panel.sessions_button.click()
        _pump_deferred()
        panel._track_rail_hover(None)
        panel.session_search.setFocus()
        _pump_deferred()

        assert panel.rail_hover_row() == -1, "这条用例的前提：没有悬停、没进过鼠标"
        row = 1 if panel.session_list.count() > 1 else 0
        if row == panel.session_list.currentRow():
            row = 0 if row else 1          # 选中行本来就会画删除键，换一行量
        item = panel.session_list.item(row)
        item.setData(asst_chrome.TIME_ROLE, "")
        panel.session_list.viewport().repaint()
        _pump_deferred()

        rect = panel.session_list.visualItemRect(item)
        delete_box = _delete_box(rect)
        menu_box = [
            box for kind, box in asst_chrome.rail_row_actions(rect, busy=False)
            if kind == asst_chrome.ACTION_MENU
        ][0]
        shot = panel.session_list.viewport().grab().toImage()

        def colors_in(box):
            return {
                shot.pixelColor(x, y).name()
                for x in range(int(box.left()) + 2, int(box.right()) - 1)
                for y in range(int(box.top()) + 2, int(box.bottom()) - 1)
            }

        assert len(colors_in(menu_box)) > 1, "常态的更多键必须在屏上"
        assert len(colors_in(delete_box)) <= 1, "没悬停、没选中时删除键不许画在屏上"
        assert [kind for kind, _box in asst_chrome.rail_visible_actions(
            rect, selected=False, hovered=False)] == [asst_chrome.ACTION_MENU]
        assert [kind for kind, _box in asst_chrome.rail_visible_actions(
            rect, hovered=True)] == [asst_chrome.ACTION_MENU, asst_chrome.ACTION_DELETE]
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_a_row_action_click_works_without_hovering_first(tmp_path, monkeypatch):
    """C 批次：常态唯一可见的更多键不靠悬停也命中；删除键只在露出之后可点。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed_sessions(cfg, [("第一条", "第一条消息"), ("第二条", "第二条消息")])
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.refresh_sessions()
        panel.sessions_button.click()
        _pump_deferred()
        row = _first_session_row(panel)
        if row == panel.session_list.currentRow():
            row = _row_of_session(panel, _session_ids(panel)[1])
        item = panel.session_list.item(row)
        target = item.data(Qt.ItemDataRole.UserRole)
        rect = panel.session_list.visualItemRect(item)
        delete_box = _delete_box(rect)
        menu_box = [
            box for kind, box in asst_chrome.rail_row_actions(rect, busy=False)
            if kind == asst_chrome.ACTION_MENU
        ][0]
        viewport = panel.session_list.viewport()
        assert panel.rail_hover_row() == -1, "前提：没有悬停"

        opened = []
        monkeypatch.setattr(panel, "_open_session_menu",
                            lambda sid, _pos: opened.append(sid))
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=menu_box.center().toPoint())
        _pump_deferred()
        assert opened == [target], "常态的更多键没有命中这一行"

        # 藏起来的删除槽不接命中：点在那里只当普通行点击，不删除。
        monkeypatch.setattr(panel, "_confirm_delete_session", lambda title: True)
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton,
                         pos=delete_box.center().toPoint())
        _pump_deferred()
        assert _row_of_session(panel, target) >= 0, "未露出的删除槽不应触发删除"

        # 悬停露出删除键之后才真正删除（离屏平台直接投递，不依赖全局光标）。
        _hover_list_row(viewport, rect.center())
        _pump_deferred()
        assert panel.rail_hover_row() == row
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton,
                         pos=delete_box.center().toPoint())
        _pump_deferred()
        assert _row_of_session(panel, target) == -1, "悬停露出后删除键应当可点"
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_the_suggestion_row_ends_with_a_light_chevron(tmp_path):
    """2026-11-21 静态视觉批：尾部是**一枚轻量箭头**（不是每条重复的「试试」）。

    形状是带杆箭头（"进这一条"），尺寸 12px、紧跟在说明文字后面（0..16px），
    不会飘到行的另一端——上一版那枚 `→` 落在 498px 处的问题不再复现。
    """
    panel, _, _ = _panel_with_suggestions(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        empty = panel.empty_state
        assert empty.suggestions, "空态要有建议行"
        for row in empty.suggestions:
            assert not hasattr(row, "try_label"), "「试试」标签已撤"
            chevron = row.findChild(asst_chrome.Chevron)
            assert chevron is not None and chevron.is_stem(), "尾部是一枚带杆箭头"
            assert chevron.width() == 12, chevron.width()
            left = row.title_label.mapTo(row, QPoint(0, 0)).x()
            text_right = left + QFontMetrics(
                row.title_label.font()).horizontalAdvance(row.title_label.text())
            arrow_left = chevron.mapTo(row, QPoint(0, 0)).x()
            assert 0 <= arrow_left - text_right <= 24, (arrow_left, text_right)
    finally:
        panel.close()
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()


def test_esc_while_busy_puts_the_panel_away_without_stopping_the_turn(tmp_path):
    """B1 的另一半：忙时 **Esc** 只是把它收起来，回合照跑（K6B2 的原口径）。

    W66-B1 把"关窗"改成先问一句之后，"隐藏但回合继续跑"这条手势只剩 Esc 这一条路，
    `tests/test_assistant_close_reopen.py` 那一整族（20 条生命周期）就是从它进。
    这条钉子保证那条路没被顺手关掉：Esc 不出确认条、不停回合、只隐藏。
    """
    panel, service, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        app.processEvents()
        _send(panel, service, "长任务")
        assert panel.has_live_work() is True

        QTest.keyClick(panel, Qt.Key.Key_Escape)
        _pump_deferred()
        assert panel.isHidden(), "Esc 忙时只隐藏（K6B2：先 hide 不 accept）"
        assert service.stopped_calls == 0, "Esc 不许停这一轮"
        assert panel.has_live_work() is True, "回合还在跑"
        assert not panel.close_confirm.is_open(), "Esc 不摆关窗确认条"
    finally:
        if shiboken6.isValid(panel):
            panel.deleteLater()
        _pump_deferred()
