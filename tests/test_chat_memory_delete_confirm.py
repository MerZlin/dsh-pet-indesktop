# -*- coding: utf-8 -*-
"""记忆管理页里两个「一条记忆就没了」的入口必须二次确认。

同一类缺陷的另两个面（前两批修的是两台聊天窗的会话删除/清空）：

1. **记忆列表行末的「删除」**（`ChatMemoryDialog._delete_entry`）：`MemoryStore.remove`
   直接改写 `memory.json`、把那条记忆从列表里拿掉，**没有撤销**——`undo_dream` 只撤
   「整理」，而且整理之后又有任何新增/修改/删除就拒绝（`status="diverged"`）。
   同一页的「全部清空…」本来就有确认框，单条删除却没有，点一下这条记忆就没了。
2. **疑似冲突行的「保留左/保留右」**（`ChatMemoryDialog._keep_side`）：同样是
   `memory.remove` 真删另一条；候选行正文按 40 字截断，用户看到的只是半句话。

两份文案必须各说各的：单条删除说的是「删掉这一条、找不回来」，冲突行说的是
「保留另一条就会删掉这一条」，与「全部清空」的「删除全部 N 条」不是同一句话。

测法：真 `ChatMemoryDialog`（真 JSON 文件、`tmp_path` 隔离），点**真按钮**；确认框是
`QMessageBox.question` 建出来的真模态框，作答用一次性定时器在真实嵌套事件循环里找到
它、点真 Yes / 真 No / 发真 Esc / 真关窗。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton  # noqa: E402
import sys

_RETRY_LIMIT = 400
NOW = datetime.now().astimezone()
#: 本模块导入时（autouse 夹具还没跑）抓到的**真** ``QMessageBox.question``。
#: ``tests/conftest.py::_no_modal_message_boxes`` 全局把它换成"直接返回 No"的桩
#: （CI 上模态框会永久阻塞），而本文件要测的恰好是"框真的弹起来、真按钮改变结果"，
#: 所以每个用例先把它换回来——conftest 的文档明确要求这类用例自行 monkeypatch 这个 seam。
_REAL_QUESTION = QMessageBox.question


def _ui():
    return QApplication.instance() or QApplication([])


def _visible_box():
    for widget in _ui().allWidgets():
        if isinstance(widget, QMessageBox) and widget.isVisible():
            return widget
    return None


def _arm_box_answer(seen, answer, before_answer=None):
    state = {"tries": 0, "abort": False, "answered": False}

    def step():
        if state["abort"] or state["tries"] > _RETRY_LIMIT:
            return
        state["tries"] += 1
        box = _visible_box()
        if box is None:
            QTimer.singleShot(5, step)
            return
        seen.append(box)
        if before_answer is not None:
            before_answer(box)
        state["answered"] = True
        answer(box)

    QTimer.singleShot(0, step)
    return state


def _entry(entry_id, text, **extra):
    iso = (NOW - timedelta(days=2)).isoformat()
    entry = {"id": entry_id, "text": text, "source": "auto", "layer": "fact", "hits": 1,
             "created_at": iso, "updated_at": iso, "archived": False}
    entry.update(extra)
    return entry


def _seed(mem, entries):
    mem.path.parent.mkdir(parents=True, exist_ok=True)
    mem.path.write_text(json.dumps({"version": 1, "entries": entries},
                                   ensure_ascii=False), encoding="utf-8")


def _dialog(tmp_path, entries):
    from pet.chat.ai_settings_page import ChatMemoryDialog
    from pet.chat.memory import ChatMemory

    _ui()
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, entries)
    dialog = ChatMemoryDialog(mem)
    dialog._config = {}
    dialog.show()
    _ui().processEvents()
    return mem, dialog


def _row_delete_button(dialog, entry_id):
    return dialog.findChild(QPushButton, f"chat-memory-delete-{entry_id}")


def _click(widget):
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)


def _click_named(dialog, object_name):
    """按 objectName 找真按钮再点；找不到就先断言（点 None 是原生崩溃，不是失败）。"""
    button = dialog.findChild(QPushButton, object_name)
    assert button is not None, f"找不到按钮 {object_name!r}"
    _click(button)
    return button


def _memories(mem):
    return [entry["text"] for entry in mem.load() or []]


# ---------------------------------------------------------------- 1. 单条删除先问
def test_memory_row_delete_asks_before_deleting(tmp_path, monkeypatch):
    app = _ui()
    monkeypatch.setattr(QMessageBox, "question", _REAL_QUESTION)
    mem, dialog = _dialog(tmp_path, [
        _entry("m1", "我不吃辣"),
        _entry("m2", "周三有课"),
    ])
    before_bytes = mem.path.read_bytes()
    button = _row_delete_button(dialog, "m1")
    assert button is not None, "记忆行里找不到「删除」按钮"
    assert button.text() == "删除"

    seen = []
    before = []

    def check_nothing_happened_yet(_box):
        before.append({
            "on_disk": _memories(mem),
            "bytes_same": mem.path.read_bytes() == before_bytes,
        })

    state = _arm_box_answer(seen, lambda box: box.button(
        QMessageBox.StandardButton.Yes).click(), before_answer=check_nothing_happened_yet)
    _click(button)
    state["abort"] = True
    app.processEvents()

    assert seen, (
        "点记忆行上的「删除」之后没有任何确认框出现，这条记忆已经被直接删掉了："
        f"memory.json 里现在只剩 {_memories(mem)!r}"
        "（`MemoryStore.remove` 真删，`undo_dream` 只撤整理、拒绝撤销之后的删除）"
    )
    assert before == [{"on_disk": ["我不吃辣", "周三有课"], "bytes_same": True}], (
        "确认之前记忆就已经被删/被改写了"
    )
    assert _memories(mem) == ["周三有课"], "确认之后必须真删掉这一条"
    dialog.close()
    dialog.deleteLater()
    app.processEvents()


# ---------------------------------------------------------------- 2. 文案各说各的
@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 对话框标题或提示文本读取差异")
def test_single_delete_wording_is_not_the_clear_all_wording(tmp_path, monkeypatch):
    app = _ui()
    monkeypatch.setattr(QMessageBox, "question", _REAL_QUESTION)
    mem, dialog = _dialog(tmp_path, [_entry("m1", "我不吃辣"), _entry("m2", "周三有课")])

    captured = []

    def capture_and_dismiss(box):
        # 静态 `QMessageBox.question` 返回后就把 C++ 对象删了：正文必须在框里读
        captured.append({"title": box.windowTitle(), "text": box.text()})
        box.button(QMessageBox.StandardButton.No).click()

    state = _arm_box_answer([], capture_and_dismiss)
    _click_named(dialog, "chat-memory-delete-m1")
    state["abort"] = True
    app.processEvents()
    assert captured, "单条删除没有弹确认框"
    text = captured[0]["text"]
    title = captured[0]["title"]

    # 说的是「这一条 + 找不回来」，并且把要删的那一条原样给用户看
    assert "这条" in text or "这条记忆" in text, f"单条删除没说清删的是一条：{text!r}"
    assert "不可" in text or "找不回来" in text, f"没说清删了就没了：{text!r}"
    assert "我不吃辣" in text, f"确认框里没写出要删哪一条：{text!r}"
    assert "全部" not in text, f"单条删除照抄了「全部清空」那一句：{text!r}"

    # 与「全部清空」的既有文案不是同一句（同一页两个删除动作，话必须分得开）
    reference_titles = []

    def capture_reference(box):
        reference_titles.append(box.windowTitle())
        box.button(QMessageBox.StandardButton.No).click()

    _arm_box_answer([], capture_reference)
    _click(dialog.clear_btn)
    app.processEvents()
    assert reference_titles, "「全部清空」的确认框没弹出来（前提被破坏）"
    assert title != reference_titles[0], "单条删除与全部清空用了同一个标题"

    assert _memories(mem) == ["我不吃辣", "周三有课"], "取消之后一条都不许少"
    dialog.close()
    dialog.deleteLater()
    app.processEvents()


# ---------------------------------------------------------------- 3. 不确认就不删
def _dismiss_box(box, how: str) -> None:
    if how == "no":
        no_button = box.button(QMessageBox.StandardButton.No)
        assert no_button is not None, "确认框里找不到「No」按钮"
        no_button.click()
    elif how == "escape":
        QTest.keyClick(box, Qt.Key.Key_Escape)
    elif how == "close":
        box.close()
    else:  # pragma: no cover - 参数写错直接失败
        raise AssertionError(how)


@pytest.mark.parametrize("how", ["no", "escape", "close"])
def test_dismissed_single_delete_keeps_the_memory(tmp_path, monkeypatch, how):
    app = _ui()
    monkeypatch.setattr(QMessageBox, "question", _REAL_QUESTION)
    mem, dialog = _dialog(tmp_path, [_entry("m1", "我不吃辣"), _entry("m2", "周三有课")])
    before_bytes = mem.path.read_bytes()

    seen = []
    state = _arm_box_answer(
        seen, lambda box: _dismiss_box(box, how),
        before_answer=lambda box: _ui().processEvents())
    _click_named(dialog, "chat-memory-delete-m1")
    state["abort"] = True
    app.processEvents()

    assert seen, f"点「删除」之后没有任何确认框出现（{how} 无处可点），记忆已被直接删掉"
    assert _memories(mem) == ["我不吃辣", "周三有课"], f"{how} 之后记忆不该被删"
    assert mem.path.read_bytes() == before_bytes, f"{how} 之后 memory.json 不该被改写"
    dialog.close()
    dialog.deleteLater()
    app.processEvents()


# ---------------------------------------------------------------- 4. 冲突行「保留左/右」
def _conflict_pair_entries():
    return [
        _entry("c1", "我每天晚上10点整就上床睡觉休息"),
        _entry("c2", "我每天晚上11点整就上床睡觉休息"),
        _entry("x1", "我不吃辣"),
    ]


def test_keep_side_asks_before_dropping_the_other_memory(tmp_path, monkeypatch):
    app = _ui()
    monkeypatch.setattr(QMessageBox, "question", _REAL_QUESTION)
    mem, dialog = _dialog(tmp_path, _conflict_pair_entries())
    dialog._reload_dream()
    app.processEvents()
    button = dialog.findChild(QPushButton, "chat-memory-dream-keep-c1-c2")
    assert button is not None, "疑似冲突行里找不到「保留左」按钮"
    before_bytes = mem.path.read_bytes()

    seen = []
    before = []
    texts = []

    def capture(box):
        before.append(mem.path.read_bytes() == before_bytes)
        texts.append(box.text())      # 静态 question 返回后 C++ 对象就没了，这里先读

    def answer_yes(box):
        box.button(QMessageBox.StandardButton.Yes).click()

    state = _arm_box_answer(seen, answer_yes, before_answer=capture)
    _click(button)
    state["abort"] = True
    app.processEvents()

    assert seen, (
        "点「保留左」之后没有任何确认框出现，另一条记忆已经被直接删掉了："
        f"{_memories(mem)!r}"
    )
    assert before == [True], "确认之前记忆就已经被删/被改写了"
    text = texts[0]
    # 要删的那一条必须原样写在框里——冲突行只显示 40 字截断
    assert "我每天晚上11点整就上床睡觉休息" in text, (
        f"确认框没写出要被删掉的那一条（候选行只有 40 字截断）：{text!r}"
    )
    assert "找不回来" in text or "不可" in text, f"没说清删了就没了：{text!r}"
    assert _memories(mem) == ["我每天晚上10点整就上床睡觉休息", "我不吃辣"], (
        "确认之后必须删掉没被保留的那一条"
    )
    dialog.close()
    dialog.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("how", ["no", "escape", "close"])
def test_dismissed_keep_side_keeps_both_memories(tmp_path, monkeypatch, how):
    app = _ui()
    monkeypatch.setattr(QMessageBox, "question", _REAL_QUESTION)
    mem, dialog = _dialog(tmp_path, _conflict_pair_entries())
    dialog._reload_dream()
    app.processEvents()
    before_bytes = mem.path.read_bytes()

    seen = []
    state = _arm_box_answer(seen, lambda box: _dismiss_box(box, how))
    _click_named(dialog, "chat-memory-dream-keep-c1-c2")
    state["abort"] = True
    app.processEvents()

    assert seen, f"点「保留左」之后没有任何确认框出现（{how} 无处可点），另一条已被删"
    assert mem.path.read_bytes() == before_bytes, f"{how} 之后 memory.json 不该被改写"
    assert _memories(mem) == [
        "我每天晚上10点整就上床睡觉休息", "我每天晚上11点整就上床睡觉休息", "我不吃辣",
    ], f"{how} 之后两条都该留着"
    dialog.close()
    dialog.deleteLater()
    app.processEvents()
