# -*- coding: utf-8 -*-
"""P1-2 回归：任一异步写入在飞时提交行内编辑，文本不得静默丢失。

判据（DS 盲审 P1-2）：

1. 写 RPC 被 Event 屏障挡住时，对另一行双击就地改并回车/失焦：
   输入的那一版立刻留在行上（可恢复草稿 + 可见状态），屏障放行后按序提交；
2. 先发的写在途回执（更旧的正文/草稿快照）不能覆盖这期间的新编辑；
3. 同一写忙窗口里 `_act` / `_on_remember` / `_on_undo` 的点击要有可见原因，
   不是静默吞掉。
"""
from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QVBoxLayout, QWidget  # noqa: E402

from tests.test_assistant_memory_page_authoring import (  # noqa: E402
    _FakeMemoryStore,
    _entry,
)

_APP: list = []


def _qapp():
    from PySide6.QtWidgets import QApplication

    if _APP:
        return _APP[0]
    app = QApplication.instance() or QApplication([])
    _APP.append(app)
    return app


class _GatedStore(_FakeMemoryStore):
    """写 RPC 先停在自己的 Event 屏障上（按到达顺序取下一道闸）。"""

    def __init__(self, entries=None, **kwargs):
        super().__init__(entries, **kwargs)
        self.gates: list[threading.Event] = []
        self.gated_operations: set[str] = set()
        self.entered = threading.Event()

    def call(self, method, params=None):
        payload = dict(params or {})
        operation = payload.get("operation") if method == "memory.mutate" else method
        if operation in self.gated_operations and self.gates:
            gate = self.gates.pop(0)
            self.entered.set()
            gate.wait(5.0)
        return super().call(method, params)


def _wait(widget, budget: float = 8.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _widget(store):
    _qapp()
    from pet.assistant import memory_page

    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store))
    _wait(widget)
    return widget


def _show(widget):
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(widget.widget)
    host.show()
    _qapp().processEvents()
    return host


def _cleanup(widget, host):
    host.close()
    host.deleteLater()
    widget.widget.deleteLater()
    _qapp().processEvents()


def _frames(store) -> list[dict]:
    return [params for method, params in store.calls if method == "memory.mutate"]


def _page_row(widget, entry_id: str):
    return next(row for row in widget.page.rows() if row.id == entry_id)


def _begin_inline_edit(widget, entry_id: str):
    row = widget.rows_list.row_for(entry_id)
    assert row is not None, f"列表里没有 {entry_id}"
    QTest.mouseDClick(row.text_label, Qt.MouseButton.LeftButton)
    assert row.editor is not None, "双击主行后没有出现真实的行内编辑框"
    return row


def _pump_until(event: threading.Event, budget: float = 5.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        _qapp().processEvents()
        if event.is_set():
            return True
        time.sleep(0.005)
    _qapp().processEvents()
    return event.is_set()


def _release_all(store):
    for gate in store.gates:
        gate.set()
    store.gates = []
    store.gated_operations = set()


def test_enter_edit_on_another_row_during_inflight_write_is_kept_then_submitted_in_order():
    store = _GatedStore([
        _entry("mem:1", text="第一条待删除"),
        _entry("mem:2", text="第二条原文"),
    ])
    widget = _widget(store)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"forget"}
    try:
        first_row = widget.rows_list.row_for("mem:1")
        assert first_row is not None and first_row.action_button is not None
        first_row.action_button.click()
        assert store.entered.wait(3.0), "删除写 RPC 没有开始"
        assert widget.is_busy(), "删除已经在飞，页面却没标成写入中"
        assert widget.note.isVisibleTo(widget.widget)
        assert "正在" in widget.note.text(), widget.note.text()

        row = _begin_inline_edit(widget, "mem:2")
        typed = "第二条在写入途中改过"
        row.editor.setText(typed)
        QTest.keyClick(row.editor, Qt.Key.Key_Return)

        target = _page_row(widget, "mem:2")
        assert widget.page.draft_text(target) == typed, "在飞写入窗口里敲的字被丢了"
        assert typed in widget.rows_list.texts(), widget.rows_list.texts()
        shown_row = widget.rows_list.row_for("mem:2")
        assert shown_row is not None
        assert "没有丢" in shown_row.toolTip(), shown_row.toolTip()
        assert widget.note.isVisibleTo(widget.widget)
        assert "修改" in widget.note.text(), widget.note.text()
        assert [frame["operation"] for frame in _frames(store)] == []

        gate.set()
        _wait(widget)
        operations = [frame["operation"] for frame in _frames(store)]
        assert operations == ["forget", "revise"], operations
        revise = _frames(store)[1]
        assert revise["entryId"] == "mem:2", revise
        assert revise["draft"]["text"] == typed, revise
        assert revise["expectedRevision"] == 2, revise
        assert store.entries["mem:2"]["text"] == typed
        final_row = _page_row(widget, "mem:2")
        assert final_row.text == typed
        assert final_row.revision == 3
        assert widget.rows_list.texts() == [typed]
        assert not widget.page.has_draft(final_row)
    finally:
        _release_all(store)
        _cleanup(widget, host)


def test_focus_out_commit_during_inflight_write_keeps_the_draft_and_submits_after():
    store = _GatedStore([
        _entry("mem:1", text="第一条待删除"),
        _entry("mem:2", text="第二条原文"),
    ])
    widget = _widget(store)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"forget"}
    try:
        first_row = widget.rows_list.row_for("mem:1")
        assert first_row is not None and first_row.action_button is not None
        first_row.action_button.click()
        assert store.entered.wait(3.0), "删除写 RPC 没有开始"

        row = _begin_inline_edit(widget, "mem:2")
        typed = "失焦提交也不能丢"
        row.editor.setText(typed)
        row.editor.setFocus()
        _qapp().processEvents()
        assert row.editor is not None and row.editor.hasFocus(), "编辑框没有拿到焦点"
        widget.search.setFocus()
        _qapp().processEvents()
        assert row.editor is None, "焦点离开后编辑框没有提交关闭"

        target = _page_row(widget, "mem:2")
        assert widget.page.draft_text(target) == typed, "失焦提交的那一版被丢了"
        assert typed in widget.rows_list.texts(), widget.rows_list.texts()
        assert "修改" in widget.note.text(), widget.note.text()

        gate.set()
        _wait(widget)
        assert [frame["operation"] for frame in _frames(store)] == ["forget", "revise"]
        assert _frames(store)[1]["draft"]["text"] == typed
        assert store.entries["mem:2"]["text"] == typed
        assert _page_row(widget, "mem:2").text == typed
    finally:
        _release_all(store)
        _cleanup(widget, host)


def test_old_receipt_does_not_overwrite_a_newer_edit_on_the_same_row():
    store = _GatedStore([_entry("mem:1", text="原文")])
    widget = _widget(store)
    host = _show(widget)
    first_gate = threading.Event()
    second_gate = threading.Event()
    store.gates = [first_gate, second_gate]
    store.gated_operations = {"revise"}
    try:
        row = _begin_inline_edit(widget, "mem:1")
        row.editor.setText("第一版")
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert store.entered.wait(3.0), "第一次修改没有开始"

        row = _begin_inline_edit(widget, "mem:1")
        row.editor.setText("第二版")
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert _page_row(widget, "mem:1") is not None
        assert widget.page.draft_text(_page_row(widget, "mem:1")) == "第二版"
        assert widget.rows_list.texts() == ["第二版"]

        store.entered.clear()
        first_gate.set()
        assert _pump_until(store.entered), "排队中的第二次修改没有开始提交"
        # 旧回执（服务端第一版正文/旧草稿快照）落地后，新编辑不能被盖回去。
        assert store.entries["mem:1"]["text"] == "第一版"
        assert widget.page.draft_text(_page_row(widget, "mem:1")) == "第二版"
        assert widget.rows_list.texts() == ["第二版"]

        second_gate.set()
        _wait(widget)
        frames = _frames(store)
        assert [frame["draft"]["text"] for frame in frames] == ["第一版", "第二版"], frames
        assert [frame["expectedRevision"] for frame in frames] == [2, 3], frames
        assert store.entries["mem:1"]["text"] == "第二版"
        final_row = _page_row(widget, "mem:1")
        assert final_row.text == "第二版"
        assert widget.rows_list.texts() == ["第二版"]
        assert not widget.page.has_draft(final_row)
    finally:
        _release_all(store)
        _cleanup(widget, host)


def test_clicks_on_other_write_controls_during_busy_show_a_visible_reason():
    store = _GatedStore([
        _entry("mem:1", text="第一条待删除"),
        _entry("mem:2", text="第二条"),
    ])
    widget = _widget(store)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"forget"}
    try:
        first_row = widget.rows_list.row_for("mem:1")
        assert first_row is not None and first_row.action_button is not None
        first_row.action_button.click()
        assert store.entered.wait(3.0), "删除写 RPC 没有开始"

        widget.new_text.setText("等上一项结束后再记")
        widget.remember.click()
        assert widget.new_text.text() == "等上一项结束后再记", "被拒的点击不该清掉输入"
        assert widget.note.isVisibleTo(widget.widget)
        assert "还没结束" in widget.note.text(), widget.note.text()

        widget._act("mem:2")
        assert widget.note.isVisibleTo(widget.widget)
        assert "还没结束" in widget.note.text(), widget.note.text()

        widget.undo_button.click()
        assert widget.note.isVisibleTo(widget.widget)
        assert "还没结束" in widget.note.text(), widget.note.text()
        assert "撤销" in widget.note.text(), widget.note.text()

        assert [frame["operation"] for frame in _frames(store)] == []
        assert store.entries["mem:2"]["status"] == "active"

        gate.set()
        _wait(widget)
        assert [frame["operation"] for frame in _frames(store)] == ["forget"]
        assert "mem:3" not in store.entries
        assert store.entries["mem:2"]["status"] == "active"
        assert widget.new_text.text() == "等上一项结束后再记"

        # 写窗口过去之后，同一个控件照常可用（不是被永久禁用）。
        widget.remember.click()
        _wait(widget)
        assert [frame["operation"] for frame in _frames(store)] == ["forget", "add"]
    finally:
        _release_all(store)
        _cleanup(widget, host)
