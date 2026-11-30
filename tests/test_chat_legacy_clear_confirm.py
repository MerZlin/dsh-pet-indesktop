# -*- coding: utf-8 -*-
"""经典聊天窗（「肥鱼牌小手机」）「清空当前会话」必须二次确认。

同一条线的另一半（#447 修的是同一排工具栏里的「删除当前会话」）。`SessionStore.clear`
清掉消息后立刻保存，没有回收站、没有撤销：误触一次，这个会话的全部聊天记录就没了。

与删除的**语义差异**是这份用例的重点：清空不是"这个对话没了"，而是"这个对话还在、
里面的内容没了"。所以：

1. **确认之前不清**：点按钮时对话框必须先起来，此刻消息还在内存里、还在盘上；
2. **不确认就不清**：取消 / Esc / 关窗三条真实的关框路径，消息一条不少，`store.clear`
   一次都没被调用；
3. **确认之后才清，且会话仍在**：消息清空、会话文件仍在（没被连带删掉）、当前会话没变；
4. **文案说的是「清空」不是「删除」**：弹出的是同一个 `DeleteConversationDialog` 类
   （复用，不另画一个），但正文必须如实说"记录不可恢复、对话本身保留"，不许照抄
   "删除后，该对话将不可恢复"。

测法同 `tests/test_chat_legacy_delete_confirm.py`：真 `QApplication` + offscreen QPA，
真控件、真按钮（`QTest.mouseClick`）、真模态框；作答用一次性定时器在真实嵌套事件循环里
找到真对话框、点真按钮 / 发真 Esc / 真关窗。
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


def _legacy_window(tmp_path, *, message: str = "陪我说说话"):
    from pet.chat.legacy_widgets import ChatWindow
    from pet.chat.models import ChatMessage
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


# ---------------------------------------------------------------- 1. 确认之前不清
def test_legacy_clear_button_asks_before_clearing(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QLabel
    from pet.chat import widgets as chat_widgets

    app = _ui()
    window = _legacy_window(tmp_path, message="这条消息不许被误清")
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
        "legacy 给清空另画了一个对话框：两套承诺会分叉"
    )
    assert before == [{
        "on_disk_messages": ["这条消息不许被误清"],
        "memory_messages": ["这条消息不许被误清"],
        "current": session_id,
    }], "确认之前消息就已经被清掉了"

    # 确认之后：消息没了，但**会话还在**、当前会话没变（清空 ≠ 删除）
    assert on_disk_after is not None, "清空把整个会话删掉了：清空只该清消息"
    assert on_disk_after.messages == [], "确认之后消息必须真清空"
    assert window.session.session_id == session_id, "清空不该切换会话"
    assert calls == [session_id], f"确认之后应当恰好清空一次：{calls}"
    assert window.store.load(session_id, "shenshen") is not None, "会话文件必须还在"
    window.close()
    app.processEvents()


# ---------------------------------------------------------------- 2. 文案语义
def test_legacy_clear_dialog_speaks_about_clearing_not_deleting(tmp_path):
    """确认框说的必须是「记录不可恢复、对话本身保留」，不许照抄删除那一句。"""
    from PySide6.QtWidgets import QLabel
    from pet.chat import widgets as chat_widgets

    app = _ui()
    window = _legacy_window(tmp_path)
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
    reference_confirm = reference.findChild(
        QPushButton, CONFIRM_BUTTON).text()
    reference_window_title = reference.windowTitle()
    reference.deleteLater()

    # 说的是"清空 + 记录不可恢复 + 对话保留"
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
def test_legacy_clear_dismissed_dialog_keeps_everything(tmp_path, monkeypatch, how):
    app = _ui()
    window = _legacy_window(tmp_path, message="这条消息不许丢")
    session_id = window.session.session_id
    calls = _spy_store_clear(monkeypatch, window)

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
