# -*- coding: utf-8 -*-
"""现代聊天窗「清空当前会话」必须二次确认（#447 那条线的第三个入口）。

修前形态：`pet/chat/window_base.py::ChatWindowView.clear_session` 与经典窗修前**逐字相同**
——`store.clear(self.session)` 清完立刻保存，没有回收站、没有撤销，点一下这一段的
聊天记录就没了。#447 给两台窗的「删除」都加了确认，经典窗的「清空」后来也补上了，
只剩现代窗这一个入口还是一点就清。

本文件钉住四件事：

1. **确认之前不清**：点真实工具栏按钮 → 对话框先起来，此刻内存里、盘上的消息都在，
   当前会话不变，`store.clear` 一次都没被调用；
2. **不确认就不清**：取消 / Esc / 关窗三条真实关框路径，消息一条不少，`store.clear`
   一次都没被调用，**正在跑的那一轮也不许被打断**（`service.stop` 一次都没有）；
3. **确认之后才清，且会话仍在**：消息清空、会话文件还在、当前会话没变（清空 ≠ 删除）；
4. **两套窗说的是同一句话**：现代窗与经典窗的清空确认框文案逐字相同（都出自
   `pet/chat/clear_confirm.py` 那一份），且与「删除」那张框的文案不同。

测法同 `tests/test_chat_legacy_clear_confirm.py` / `test_chat_legacy_delete_confirm.py`：
真 `QApplication` + offscreen QPA，真控件、真按钮（`QTest.mouseClick`）、真模态框；
作答用一次性定时器在真实嵌套事件循环里找到真对话框、点真按钮 / 发真 Esc / 真关窗。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

DIALOG_NAME = "delete-conversation-dialog"
CONFIRM_BUTTON = "confirm-delete-button"
CANCEL_BUTTON = "cancel-delete-button"
#: 对话框重试链上限（5ms × 400 ≈ 2s）：修前没有对话框，链必须自己停下来。
_RETRY_LIMIT = 400


def _ui():
    return QApplication.instance() or QApplication([])


def _visible_dialog():
    for widget in _ui().allWidgets():
        if widget.objectName() == DIALOG_NAME and widget.isVisible():
            return widget
    return None


def _arm_dialog_answer(seen, answer, before_answer=None):
    state = {"tries": 0, "abort": False, "answered": False}

    def step():
        if state["abort"] or state["tries"] > _RETRY_LIMIT:
            return
        state["tries"] += 1
        dialog = _visible_dialog()
        if dialog is None:
            QTimer.singleShot(5, step)
            return
        seen.append(dialog)
        if before_answer is not None:
            before_answer(dialog)
        state["answered"] = True
        answer(dialog)

    QTimer.singleShot(0, step)
    return state


def _click_clear(window):
    """点真实的「清空当前会话」按钮（不是直接调 `clear_session`）。"""
    QTest.mouseClick(window.clear_button, Qt.MouseButton.LeftButton)


def _modern_window(tmp_path, *, message: str = "这条消息不许被误清"):
    from pet.chat.models import ChatMessage
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    window = ChatWindow(Config(tmp_path), "shenshen")
    window.session.messages.append(ChatMessage("user", message))
    window.store.save(window.session)
    window.store.flush()
    window.show()
    _ui().processEvents()
    return window


def _spy_store_clear(monkeypatch, window):
    """记下 `SessionStore.clear` 被调用了几次（取消路径必须一次都没有）。"""
    calls = []
    original = type(window.store).clear

    def spy(self, session):
        calls.append(session.session_id)
        return original(self, session)

    monkeypatch.setattr(type(window.store), "clear", spy)
    return calls


def _spy_service_stop(monkeypatch, window):
    """记下 `service.stop` 被调用了几次（取消路径必须一次都没有）。"""
    calls = []
    original = window.service.stop

    def spy(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    # 直接换掉绑定方法：`service` 是产品自己的对象，这里只在属性上打桩。
    monkeypatch.setattr(window.service, "stop", spy)
    return calls


# ---------------------------------------------------------------- 1. 确认之前不清
def test_clear_button_asks_before_clearing(tmp_path, monkeypatch):
    from pet.chat import widgets as chat_widgets

    app = _ui()
    window = _modern_window(tmp_path, message="这条消息不许被误清")
    session_id = window.session.session_id
    calls = _spy_store_clear(monkeypatch, window)

    seen = []
    before = []

    def check_nothing_happened_yet(_dialog):
        # 对话框已经起来了、用户还没作答——此刻消息一条都不许少
        on_disk = window.store.load(session_id, "shenshen")
        before.append({
            "on_disk_messages": [m.content for m in on_disk.messages] if on_disk else None,
            "memory_messages": [m.content for m in window.session.messages],
            "current": window.session.session_id,
            "clear_calls": list(calls),
        })

    def confirm(dialog):
        button = dialog.findChild(QPushButton, CONFIRM_BUTTON)
        assert button is not None, "确认框里找不到「清空该对话」按钮"
        button.click()

    state = _arm_dialog_answer(seen, confirm, before_answer=check_nothing_happened_yet)
    _click_clear(window)
    state["abort"] = True
    app.processEvents()

    on_disk_after = window.store.load(session_id, "shenshen")
    assert seen, (
        "点「清空当前会话」之后没有任何确认框出现，消息已经被直接清空了："
        f"store.load({session_id!r}).messages = "
        f"{[m.content for m in on_disk_after.messages] if on_disk_after else None!r}"
        "（#447 同类的不可逆动作：误触即丢记录）"
    )
    assert seen[0].objectName() == DIALOG_NAME
    # 复用而不是新造：弹出来的必须是现代窗那一个类
    assert isinstance(seen[0], chat_widgets.DeleteConversationDialog), (
        "现代窗给清空另画了一个对话框：两套承诺会分叉"
    )
    assert before == [{
        "on_disk_messages": ["这条消息不许被误清"],
        "memory_messages": ["这条消息不许被误清"],
        "current": session_id,
        "clear_calls": [],
    }], "确认之前消息就已经被清掉了"

    # 确认之后：消息没了，但**会话还在**、当前会话没变（清空 ≠ 删除）
    assert on_disk_after is not None, "清空把整个会话删掉了：清空只该清消息"
    assert on_disk_after.messages == [], "确认之后消息必须真清空"
    assert window.session.session_id == session_id, "清空不该切换会话"
    assert calls == [session_id], f"确认之后应当恰好清空一次：{calls}"
    window.close()
    app.processEvents()


# ---------------------------------------------------------------- 2. 文案语义 + 两窗同句
def test_clear_dialog_speaks_about_clearing_not_deleting(tmp_path):
    """确认框说的是「记录不可恢复、对话本身保留」，不许照抄删除那一句。"""
    from PySide6.QtWidgets import QLabel
    from pet.chat import widgets as chat_widgets

    app = _ui()
    window = _modern_window(tmp_path)
    session_id = window.session.session_id

    seen = []
    state = _arm_dialog_answer(
        seen, lambda dialog: dialog.findChild(QPushButton, CANCEL_BUTTON).click())
    _click_clear(window)
    state["abort"] = True
    app.processEvents()

    assert seen, "点「清空当前会话」之后没有任何确认框出现"
    dialog = seen[0]
    title = dialog.findChild(QLabel, "delete-dialog-title")
    detail = dialog.findChild(QLabel, "delete-dialog-detail")
    confirm = dialog.findChild(QPushButton, CONFIRM_BUTTON)
    assert title is not None and detail is not None and confirm is not None

    reference = chat_widgets.DeleteConversationDialog(1)
    reference_title = reference.findChild(QLabel, "delete-dialog-title").text()
    reference_detail = reference.findChild(QLabel, "delete-dialog-detail").text()
    reference_confirm = reference.findChild(QPushButton, CONFIRM_BUTTON).text()
    reference_window_title = reference.windowTitle()
    reference.deleteLater()

    assert "清空" in title.text(), f"清空确认框的主句没提清空：{title.text()!r}"
    assert "不可恢复" in title.text(), f"清空同样不可恢复，必须写明：{title.text()!r}"
    assert "保留" in detail.text(), (
        f"清空与删除的差别是「对话还在」，正文必须说清：{detail.text()!r}")
    assert "清空" in confirm.text(), f"确认按钮要说清它要清空：{confirm.text()!r}"

    # 语义不同，文案就不许逐字照抄删除那一张
    assert title.text() != reference_title, "清空照抄了删除的主句：两种语义变成一句承诺"
    assert detail.text() != reference_detail, "清空照抄了删除的副句（分享链接那句与清空无关）"
    assert confirm.text() != reference_confirm, "清空照抄了「删除该对话」按钮"
    assert dialog.windowTitle() != reference_window_title, "清空照抄了删除的窗口标题"

    assert window.store.load(session_id, "shenshen") is not None
    window.close()
    app.processEvents()


def test_both_windows_speak_the_same_clearing_sentence(tmp_path, monkeypatch):
    """两套皮肤的「清空」必须是同一句话：文案只能有一份（`pet/chat/clear_confirm.py`）。"""
    from PySide6.QtWidgets import QDialog, QLabel
    from pet.chat import widgets as chat_widgets

    app = _ui()
    modern = _modern_window(tmp_path)

    seen_modern = []
    state = _arm_dialog_answer(
        seen_modern, lambda dialog: dialog.findChild(QPushButton, CANCEL_BUTTON).click())
    _click_clear(modern)
    state["abort"] = True
    app.processEvents()
    assert seen_modern, "现代窗没有弹确认框"

    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    legacy = LegacyChatWindow(Config(tmp_path), "shenshen")
    legacy.show()
    app.processEvents()
    captured = []
    monkeypatch.setattr(
        chat_widgets.DeleteConversationDialog, "exec",
        lambda dialog: (captured.append(dialog), QDialog.DialogCode.Rejected)[1],
    )
    assert legacy._confirm_clear_current_session() is False
    assert captured, "经典窗没有构造清空确认框"

    def texts(dialog):
        return (
            dialog.windowTitle(),
            dialog.findChild(QLabel, "delete-dialog-title").text(),
            dialog.findChild(QLabel, "delete-dialog-detail").text(),
            dialog.findChild(QPushButton, CONFIRM_BUTTON).text(),
        )

    assert texts(seen_modern[0]) == texts(captured[0]), (
        "两套窗的清空文案分叉了：同一个动作在两种皮肤里说了两句话"
    )
    modern.close()
    legacy.close()
    app.processEvents()


# ---------------------------------------------------------------- 3. 不确认就不清
def _dismiss(dialog, how: str) -> None:
    if how == "cancel":
        button = dialog.findChild(QPushButton, CANCEL_BUTTON)
        assert button is not None, "确认框里找不到「取消」按钮"
        button.click()
    elif how == "escape":
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
    elif how == "close":
        dialog.close()
    else:  # pragma: no cover - 参数写错直接失败
        raise AssertionError(how)


@pytest.mark.parametrize("how", ["cancel", "escape", "close"])
def test_dismissed_dialog_keeps_everything(tmp_path, monkeypatch, how):
    app = _ui()
    window = _modern_window(tmp_path, message="这条消息不许丢")
    session_id = window.session.session_id
    calls = _spy_store_clear(monkeypatch, window)
    stops = _spy_service_stop(monkeypatch, window)

    seen = []
    state = _arm_dialog_answer(
        seen, lambda dialog: _dismiss(dialog, how),
        before_answer=lambda dialog: _ui().processEvents(),
    )
    _click_clear(window)
    state["abort"] = True
    app.processEvents()

    assert seen, (
        f"点「清空当前会话」之后没有任何确认框出现（{how} 无处可点），消息已被直接清空"
    )
    assert calls == [], f"{how} 之后不许调用 store.clear：{calls}"
    assert stops == [], f"{how} 之后不许打断正在跑的那一轮（service.stop）：{stops}"
    restored = window.store.load(session_id, "shenshen")
    assert restored is not None
    assert [m.content for m in restored.messages] == ["这条消息不许丢"], (
        f"{how} 之后盘上的消息不该被清空"
    )
    assert [m.content for m in window.session.messages] == ["这条消息不许丢"], (
        f"{how} 之后内存里的消息不该被清空"
    )
    assert window.session.session_id == session_id, f"{how} 之后不该切会话"
    window.close()
    app.processEvents()
