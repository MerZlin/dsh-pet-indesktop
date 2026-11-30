# -*- coding: utf-8 -*-
"""issue #447：经典聊天窗（「肥鱼牌小手机」）「删除当前会话」必须二次确认。

事故形态（issue 正文）：标题栏那排工具栏里「删除当前会话」与「关闭窗口」长得像，
用户点错一次，会话**当场真删**——没有回收站、没有撤销。报告者丢掉的是陪伴多天的
会话记录。同一份动作在现代窗（`pet/chat/window_base.py::ChatWindowView._delete_sessions`）走的是
`DeleteConversationDialog`，经典窗漏了这一道。

本文件钉住四件事：

1. **确认之前不删**：点按钮时对话框必须先起来，此刻会话文件、窗口当前会话都还在；
2. **不确认就不删**：取消 / Esc / 关窗三条真实的关框路径，会话与消息一条不少，
   A11 的附件清理原语（`discard_session`）一次都没被调用；
3. **确认之后才删**：点了「删除该对话」才真删，并且切到下一会话（停打字机那条既有行为
   仍由 `test_chat_subsystem.py::test_legacy_delete_current_session_calls_reset` 钉住）；
4. **爆炸半径就是「聊天记录」**：经典聊天窗不消费 A11 的附件账本，删会话**不会**
   连带删掉工作区里的 staged 副本（`probe_blast_radius.py` 的对照实验见
   `evidence/45/c2-447-confirm/`）。这一条同时是「修完之后没有顺手多删东西」的守卫。

测法：真 `QApplication` + offscreen QPA，真控件、真按钮（`QTest.mouseClick`），
对话框是产品自己 new 出来的那个 `DeleteConversationDialog`——不 monkeypatch
`exec()`，也不直接调 slot 假装点击。要替用户作答时，用一次性定时器在**真实嵌套
事件循环**里找到真对话框、点真按钮 / 发真 Esc。
"""

from __future__ import annotations

import os
from pathlib import Path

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
    """在真对话框起来之后动手（取消/确认/Esc/关窗都由 ``answer`` 决定）。

    返回一个带 ``abort`` 开关的状态：修前根本没有对话框，点按钮会同步删完，
    调用方用它把重试链停掉（不让它跟到后面的用例里去）。
    """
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


def _click_delete(window):
    """点真实的「删除当前会话」按钮（不是直接调 `delete_current_session`）。"""
    QTest.mouseClick(window.delete_session_button, Qt.MouseButton.LeftButton)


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


def _spy_attachment_discard(monkeypatch):
    """记录 A11 的两个删除原语有没有被调用（取消路径必须一次都没有）。"""
    from pet.assistant import attachment_lifecycle, attachment_store

    calls = []

    def fake_store(config, session_id, **kwargs):
        calls.append(("store", session_id))
        raise AssertionError("不该走到这里")

    def fake_lifecycle(config, session_id, **kwargs):
        calls.append(("lifecycle", session_id))
        raise AssertionError("不该走到这里")

    monkeypatch.setattr(attachment_store, "discard_session", fake_store)
    monkeypatch.setattr(attachment_lifecycle, "discard_session", fake_lifecycle)
    return calls


# ---------------------------------------------------------------- 1. 确认之前不删
def test_legacy_delete_button_asks_before_deleting(tmp_path):
    from PySide6.QtWidgets import QLabel
    from pet.chat import widgets as chat_widgets

    app = _ui()
    window = _legacy_window(tmp_path)
    session_id = window.session.session_id
    assert window.store.load(session_id, "shenshen") is not None, "前提：会话已经落盘"

    seen = []
    before = []

    def check_nothing_happened_yet(_dialog):
        # 对话框已经起来了、用户还没作答——此刻任何东西都不许动
        before.append({
            "on_disk": window.store.load(session_id, "shenshen") is not None,
            "current": window.session.session_id,
        })

    def confirm(dialog):
        button = dialog.findChild(QPushButton, CONFIRM_BUTTON)
        assert button is not None, "确认框里找不到「删除该对话」按钮"
        button.click()

    state = _arm_dialog_answer(seen, confirm, before_answer=check_nothing_happened_yet)
    _click_delete(window)
    state["abort"] = True
    app.processEvents()

    assert seen, (
        "点「删除当前会话」之后没有任何确认框出现，会话已经被直接删掉了："
        f"store.load({session_id!r}) = {window.store.load(session_id, 'shenshen')!r}"
        "（issue #447 的事故形态：误触即丢失）"
    )
    assert seen[0].objectName() == DIALOG_NAME
    # 复用而不是新造：弹出来的必须是现代窗那一个类，措辞才会是同一句话
    assert isinstance(seen[0], chat_widgets.DeleteConversationDialog), (
        "legacy 用了自己的对话框：两套皮肤的承诺会分叉"
    )
    title = seen[0].findChild(QLabel, "delete-dialog-title")
    reference = chat_widgets.DeleteConversationDialog(1)
    assert title is not None and title.text() == reference.findChild(
        QLabel, "delete-dialog-title").text(), "两套皮肤弹的话必须是同一句"
    assert "不可恢复" in title.text()
    reference.deleteLater()
    assert before == [{"on_disk": True, "current": session_id}], (
        "确认之前会话就已经被删/被切换了"
    )
    assert window.store.load(session_id, "shenshen") is None, "确认之后必须真删"
    assert window.session.session_id != session_id, "删掉当前会话后要切到下一会话"
    window.close()
    app.processEvents()


# ---------------------------------------------------------------- 2. 不确认就不删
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
def test_legacy_delete_dismissed_dialog_keeps_everything(tmp_path, monkeypatch, how):
    app = _ui()
    window = _legacy_window(tmp_path, message="这条消息不许丢")
    session_id = window.session.session_id
    calls = _spy_attachment_discard(monkeypatch)

    seen = []
    state = _arm_dialog_answer(
        seen, lambda dialog: _dismiss(dialog, how),
        before_answer=lambda dialog: _ui().processEvents(),
    )
    _click_delete(window)
    state["abort"] = True
    app.processEvents()

    assert seen, (
        f"点「删除当前会话」之后没有任何确认框出现（{how} 无处可点），会话已被直接删掉"
        "（issue #447 的事故形态）"
    )
    restored = window.store.load(session_id, "shenshen")
    assert restored is not None, f"{how} 之后会话不该被删除"
    assert [m.content for m in restored.messages] == ["这条消息不许丢"]
    assert window.session.session_id == session_id, f"{how} 之后不该切会话"
    assert calls == [], f"{how} 之后不许调用附件清理原语：{calls}"
    window.close()
    app.processEvents()


# ---------------------------------------------------------------- 3. 爆炸半径
def _seed_a11_attachment_copies(config, workspace: Path, session_id: str, tmp_path: Path):
    """给**同一个 session_id** 造 A11 的现场：工作区 staged 副本 + 账本 + 快照。"""
    from pet.assistant import attachment_store as store_mod
    from pet.assistant import harness_attachments as stage_mod

    source = tmp_path / f"{session_id}-附件.txt"
    source.write_text("一份附件", encoding="utf-8")
    turn_id = f"turn-{session_id[:8]}"
    staged = stage_mod.stage(workspace, turn_id, [source])
    assert staged.ok, staged.problems
    ledger = store_mod.AttachmentLedger(config, session_id)
    assert ledger.path is not None, "这个 config 下应当开得出附件账本"
    recorded = ledger.record(turn_id=turn_id, text="带附件的一轮",
                             display_text="带附件的一轮", paths=[source], staged=staged)
    assert recorded.accepted, recorded.reason
    snapshots = ledger.files_root
    snapshots.mkdir(parents=True, exist_ok=True)
    (snapshots / "clip.png").write_bytes(b"x" * 32)
    turn_dir = workspace / stage_mod.ATTACHMENTS_DIR_NAME / turn_id
    return ledger.path, turn_dir, snapshots


def test_legacy_delete_does_not_touch_a11_attachment_copies(tmp_path):
    """经典聊天窗不消费 A11 的附件账本：删会话只删会话（不是「记录 + 附件」双丢）。

    分诊把这条缺陷记成「A11 放大了后果」。实测不是：这个窗口的删除路径从头到尾没有
    碰过 `attachment_store`，所以误触的真实代价是**聊天记录**（真删、无回收站），
    不会连带抹掉工作区副本。这条用例既钉住事实，也守住「修完别顺手多删」。
    """
    app = _ui()
    window = _legacy_window(tmp_path)
    session_id = window.session.session_id
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ledger_path, turn_dir, snapshots = _seed_a11_attachment_copies(
        window.config, workspace, session_id, tmp_path)

    seen = []
    state = _arm_dialog_answer(
        seen,
        lambda dialog: dialog.findChild(QPushButton, CONFIRM_BUTTON).click(),
    )
    _click_delete(window)
    state["abort"] = True
    app.processEvents()

    assert window.store.load(session_id, "shenshen") is None, "会话该被删掉"
    assert ledger_path.exists(), "会话删了，附件账本却跟着走了：A11 的清理不该被接进这个窗口"
    assert turn_dir.is_dir(), "工作区里的 staged 副本被连带删了（这是分诊担心的放大后果）"
    assert snapshots.exists(), "剪贴板快照被连带删了"
    window.close()
    app.processEvents()
