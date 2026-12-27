# -*- coding: utf-8 -*-
"""消息撤回的用户面入口（R3）：用户消息卡上的轻动作 + 一次点击的编排。

**先写反例**。装配复用 `tests/test_assistant_panel._FakeService`（不跑线程、不联网、零模型
调用）。钉住的九件事：

1. 运行中那一轮：hover 出「停止并编辑」，点下去**先停再撤**（等真实终态）；
2. 已结束那一轮：hover 出「编辑后重发」，点下去 fork + 原文回输入区，**不发 stop**；
3. 两条引擎各调各的入口（旧引擎 `recall_old_engine`、Harness `recall_message`）；
4. 键盘可达（Tab 进得来、Enter / Space 能按），且**不抢**输入框的 Ctrl+Z、不注册快捷键；
5. 重复点击单飞（同一轮第二次 `BUSY`，不叠加第二次等待）；
6. 拒绝 / 未静止 / 缺附件 / 分支未落盘 四种状态各有各的人话，且都不装成功；
7. 文件改动**不**自动 rewind；
8. 窄窗不挤正文（气泡宽度只由正文与内容列决定）；
9. 非用户格子（助手回答）没有这个入口。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer, Qt  # noqa: E402
from PySide6.QtGui import QShortcut  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import message_recall as recall  # noqa: E402
from pet.assistant import recall_action  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import attachment_store as attachment_store_mod  # noqa: E402
from pet.assistant import session_branches as branch_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant import turn_rewind as rewind_mod  # noqa: E402
from tests.test_assistant_panel import _FakeService, _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

TEXT = "把下载里的截图归档"


# ------------------------------------------------------------------ 辅助
def _finish(service, panel, text: str) -> str:
    rid = service.sent[-1][2]
    service.finished.emit(rid, text)
    _pump_deferred()
    asst_session.store(panel.config).flush()
    return rid


def _send(panel, service, text: str = TEXT) -> str:
    panel.set_input_text(text)
    panel.send_message()
    app.processEvents()
    return service.sent[-1][2]


def _user_bubble(panel, text: str = TEXT):
    return next(b for b in panel._bubbles if b.role == "user" and b.text() == text)


def _hover(bubble, hovered: bool = True) -> None:
    bubble.set_hovered(hovered)   # 同步生效（与既有复制行同一条判据），不额外转事件循环


def _click(bubble):
    QTest.mouseClick(bubble.recall_action.button, Qt.MouseButton.LeftButton)
    app.processEvents()


# ================================================================ 1. 运行中
def test_a_running_turn_offers_stop_and_edit_and_really_stops_first(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service)
        bubble = _user_bubble(panel)
        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_RUNNING
        assert not bubble.recall_action.button.isHidden()
        assert bubble.recall_action.button.text() == recall_action.LABEL_RUNNING

        # 停止之后的**真实终态**：排队信号，只有事件循环转起来才会到。
        QTimer.singleShot(0, lambda: service.stopped.emit(rid))
        _click(bubble)

        assert service.stopped_calls >= 1, "点这一下必须先走既有的停止入口"
        assert panel.input_text() == TEXT
        path = asst_session.session_path(cfg, panel._current_session_id())
        assert [item.branch_id for item in branch_mod.forks(path)], "静止之后才 fork"
        assert bubble.recall_action.mode() == recall_action.MODE_HIDDEN, "撤回后这格不再提供入口"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 2. 完成态
def test_a_finished_turn_offers_edit_and_resend_without_stopping(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_COMPLETED
        assert bubble.recall_action.button.text() == recall_action.LABEL_COMPLETED

        stops = service.stopped_calls
        _click(bubble)
        assert service.stopped_calls == stops, "结束态不该再发 stop"
        assert panel.input_text() == TEXT
        visible = [m.content for m in asst_session.visible_messages(cfg, panel.session)]
        assert TEXT not in visible
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 3. 两条引擎
def test_the_harness_engine_calls_the_harness_entry_with_its_turn_id(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "pipe")

        class _Lane:
            """Harness 协作对象替身：撤回身份按**投影里的 intents** 给（复审 P1 之后）。"""

            def recall_turn_id(self):
                return "turn:abc123"

            def recall_intents(self):
                return (recall.Intent(turn_id="turn:abc123", event_id="event:abc",
                                      text=TEXT),)

            def harness_session_id(self):
                return "session:h"

            def plan_items(self):
                return ()

            turn = None
            last_view = None

        panel._harness_lane = _Lane()
        panel._add_bubble("user", TEXT)
        bubble = _user_bubble(panel)
        _hover(bubble)
        assert bubble.recall_action.mode() == recall_action.MODE_COMPLETED

        seen: dict = {}

        def _fake_recall(source, *, turn_id, anchor_event_id="", **kwargs):
            seen["turn_id"] = turn_id
            seen["anchor_event_id"] = anchor_event_id
            return recall.RecallOutcome(recall.STATUS_OK, turn_id=turn_id, text=TEXT)

        monkeypatch.setattr(recall, "recall_message", _fake_recall)
        monkeypatch.setattr(recall, "recall_old_engine",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("走错了引擎")))
        _click(bubble)
        assert seen["turn_id"] == "turn:abc123"
        assert seen["anchor_event_id"] == "event:abc", "锚点跟着那一轮的 user_intent 走"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_old_engine_calls_the_old_engine_entry_with_the_message_id(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        _hover(bubble)
        message = next(m for m in panel.session.messages if m.role == "user")
        seen: dict = {}

        def _fake_old(source, *, turn_id="", **kwargs):
            seen["turn_id"] = turn_id
            return recall.RecallOutcome(recall.STATUS_OK, turn_id=turn_id, text=TEXT)

        monkeypatch.setattr(recall, "recall_old_engine", _fake_old)
        monkeypatch.setattr(recall, "recall_message",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("走错了引擎")))
        _click(bubble)
        assert seen["turn_id"] == message.message_id
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 4. 键盘
def test_the_action_is_keyboard_reachable_and_enter_activates_it(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        app.processEvents()
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        button = bubble.recall_action.button
        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus
        assert button.isVisible() is False or button.isHidden(), "没 hover 时不常驻在屏上"

        # 焦点进入这一格 → 动作出现（与复制行同一条纪律）
        bubble.body.setFocus()
        app.processEvents()
        assert not button.isHidden()

        # Tab 能走到它（焦点链在这一格之内）
        button.setFocus()
        assert QApplication.focusWidget() is button

        stops = service.stopped_calls
        QTest.keyClick(button, Qt.Key.Key_Return)
        app.processEvents()
        assert panel.input_text() == TEXT, "Enter 就是按下去"
        assert service.stopped_calls == stops
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_action_does_not_steal_the_composer_shortcuts(tmp_path):
    """不抢输入框的 Ctrl+Z，也不注册任何全局快捷键。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        _hover(bubble)

        assert bubble.recall_action.bar.findChildren(QShortcut) == []
        assert not hasattr(recall_action, "SHORTCUTS") or not recall_action.SHORTCUTS

        panel.input.clear()
        panel.input.setFocus()
        app.processEvents()
        QTest.keyClicks(panel.input, "abc")
        before = panel.input_text()
        assert before == "abc"
        QTest.keyClick(panel.input, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert panel.input_text() != before, "Ctrl+Z 仍然落在输入框上"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_only_the_last_turn_is_running_for_the_old_engine(tmp_path):
    """复审 P1-A：旧引擎里"在飞"只属于**最后那一轮**，不是每一格。

    修前 `_is_running` 的比较是 `bubbles[-1] is 最后一条用户气泡`（恒真），于是一个在飞
    请求会把屏幕上**每一格**用户消息都标成「停止并编辑」。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        for index in range(3):
            panel.set_input_text(f"第{index + 1}轮的话")
            panel.send_message()
            app.processEvents()
            if index < 2:
                rid = service.sent[-1][2]
                service.finished.emit(rid, f"第{index + 1}轮的回答")
                app.processEvents()
        # 第三轮还在飞（没有 emit finished）

        first = _user_bubble(panel, "第1轮的话")
        second = _user_bubble(panel, "第2轮的话")
        third = _user_bubble(panel, "第3轮的话")
        _hover(first)
        assert first.recall_action.button.text() == recall_action.LABEL_COMPLETED, (
            "第一轮早就结束了")
        _hover(second)
        assert second.recall_action.button.text() == recall_action.LABEL_COMPLETED
        _hover(third)
        assert third.recall_action.button.text() == recall_action.LABEL_RUNNING
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 5. 重复点击
def test_a_second_click_while_the_first_is_running_is_busy(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        _hover(bubble)

        inner: dict = {}
        real = recall.recall_old_engine

        def _slow(source, *, turn_id="", **kwargs):
            # 第一次点击的等待里再点一次（GUI 在等待中转事件循环，真的会重入）
            inner["second"] = recall_action.perform(bubble)
            return real(source, turn_id=turn_id, **kwargs)

        monkeypatch.setattr(recall, "recall_old_engine", _slow)
        first = recall_action.perform(bubble)
        assert first.status == recall.STATUS_OK
        assert inner["second"].status == recall_action.STATUS_BUSY
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 6. 状态
def test_each_refusal_state_is_shown_in_plain_words(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        _hover(bubble)

        cases = (
            (recall.STATUS_REFUSED, "这一轮还没被证明停下来"),
            (recall.STATUS_FOREIGN, "跨会话不归回"),
            (recall.STATUS_BUSY, "正在撤回"),
            (recall.STATUS_FAILED, "撤回没有完成"),
        )
        for status, needle in cases:
            monkeypatch.setattr(
                recall, "recall_old_engine",
                lambda *a, _s=status, _n=needle, **k: recall.RecallOutcome(_s, reason=_n + "（测试）"))
            outcome = recall_action.perform(bubble)
            assert outcome.status == status
            shown = " ".join((
                panel.state_text(), panel.state_label.toolTip(),
                panel.attachment_notice_text(),
                " ".join(text for text, _detail in panel._problems.values())))
            assert needle in shown, shown
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_missing_attachments_are_listed_in_plain_words(tmp_path):
    """附件挂不回来时，缺项要逐条说出来（走**真的**归还路径，不 mock 撤回）。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        source = tmp_path / "需求.txt"
        source.write_text("附件正文", encoding="utf-8")
        session_id = panel._current_session_id()
        turn_id = next(m.message_id for m in panel.session.messages if m.role == "user")
        ledger = attachment_store_mod.AttachmentLedger(cfg, session_id)
        assert ledger.record(turn_id=turn_id, text=TEXT, display_text=TEXT,
                             paths=[str(source)]).accepted
        source.unlink()                      # 撤回时这份附件已经不在了

        bubble = _user_bubble(panel)
        _hover(bubble)
        outcome = recall_action.perform(bubble)
        assert outcome.status == recall.STATUS_OK, outcome.reason
        assert outcome.missing, "缺附件必须逐项说"
        shown = " ".join((
            panel.attachment_notice_text(),
            " ".join(text for text, _detail in panel._problems.values())))
        assert "需求.txt" in shown, shown
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_branch_unsaved_state_is_honest(tmp_path, monkeypatch):
    """分支记录写不进盘：屏上要说"没保存"，而且不许说成完全成功。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        _hover(bubble)

        real_save = branch_mod._save
        monkeypatch.setattr(branch_mod, "_save", lambda *args, **kwargs: False)
        try:
            outcome = recall_action.perform(bubble)
        finally:
            monkeypatch.setattr(branch_mod, "_save", real_save)

        assert outcome.status == recall.STATUS_RESTORED_UNSAVED, outcome.status
        assert outcome.branch_record == "memory_only"
        shown = " ".join((
            panel.attachment_notice_text(),
            " ".join(text for text, _detail in panel._problems.values())))
        assert "分支记录没保存" in shown, shown
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 7. 文件不回滚
def test_recall_from_the_bubble_never_rewinds_files(tmp_path, monkeypatch):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        bubble = _user_bubble(panel)
        _hover(bubble)

        calls: list = []
        monkeypatch.setattr(rewind_mod, "list_changes",
                            lambda *a, **k: (rewind_mod.FileChange(path="a.txt"),))
        monkeypatch.setattr(rewind_mod, "restore_turn",
                            lambda *a, **k: calls.append(a) or None)
        outcome = recall_action.perform(bubble)
        assert outcome.status == recall.STATUS_OK
        assert calls == [], "消息撤回不许自动回滚文件"
        assert any("回滚" in fact for fact in outcome.facts), outcome.facts
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 8. 窄窗
def test_the_action_does_not_squeeze_the_body_in_a_narrow_window(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.resize(860, 640)
        app.processEvents()
        long_text = "把下载里的截图归档并逐个改名成日期加来源，再汇总成一个清单" * 2
        _send(panel, service, long_text)
        _finish(service, panel, "好")
        bubble = _user_bubble(panel, long_text)
        panel._sync_bubble_widths() if hasattr(panel, "_sync_bubble_widths") else None
        app.processEvents()
        narrow = bubble.surface.width()

        _hover(bubble)
        assert not bubble.recall_action.button.isHidden()
        assert bubble.surface.width() == narrow, "动作行不许把气泡挤宽"
        assert bubble.recall_action.bar.height() == theme.ACTION_ROW_HEIGHT == 28, (
            "动作行高只有一个真值 theme.ACTION_ROW_HEIGHT")
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 9. 只有用户格
def test_the_assistant_bubble_has_no_recall_entry(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        _send(panel, service)
        _finish(service, panel, "回答一")
        assistant = next(b for b in panel._bubbles if b.role == "assistant")
        assert getattr(assistant, "recall_action", None) is None
    finally:
        panel.deleteLater()
        _pump_deferred()
