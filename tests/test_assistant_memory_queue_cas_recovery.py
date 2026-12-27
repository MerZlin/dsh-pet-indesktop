# -*- coding: utf-8 -*-
"""N-P1-06 / N-P2-03 回归：排队行内编辑的 CAS 票据与关窗后草稿恢复。

判据：

1. X 写在飞、Y 基于 r2 排队；外部写者把 Y 升到 r3，X 回读后不得自动用 r3 覆盖；
2. 同一行前一笔冲突/失败后，后续排队修改不得自动重放；
3. 关窗前已经提示「稍后按顺序保存」的行内修改必须持久化，重开后明确恢复为草稿。
"""
from __future__ import annotations

import os
import threading
import time
import types
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
import shiboken6  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QVBoxLayout, QWidget  # noqa: E402

from tests.test_assistant_memory_page_authoring import _entry  # noqa: E402
from tests.test_assistant_memory_page_inline_busy import (  # noqa: E402
    _GatedStore,
    _begin_inline_edit,
    _frames,
    _page_row,
    _pump_until,
    _qapp,
    _release_all,
)


def _wait(widget, budget: float = 8.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _widget(store, *, config=None, limit=None):
    _qapp()
    from pet.assistant import memory_page

    page = (memory_page.MemoryPage(store) if limit is None
            else memory_page.MemoryPage(store, limit=limit))
    widget = memory_page.MemoryWidget(page, config=config)
    _wait(widget)
    return widget


class _PagedGatedStore(_GatedStore):
    """带游标分页 + 写闸的记忆替身（`_GatedStore.entries` 是 dict）。"""

    def _query(self, params):
        scope = params.get("scope")
        limit = max(1, int(params.get("limit") or 0))
        rows = [dict(entry) for entry in self.entries.values()
                if entry["scope"] == scope]
        start = self._offset(params.get("cursor"), scope)
        window = rows[start:start + limit]
        truncated = max(0, len(rows) - start - limit)
        reply = {"kind": "memoryQuery", "entries": window,
                 "truncated": truncated, "scopes": [scope]}
        reply["nextCursor"] = f"cur:{scope}:{start + limit}" if truncated else None
        return reply

    @staticmethod
    def _offset(cursor, scope) -> int:
        if not cursor:
            return 0
        prefix = f"cur:{scope}:"
        assert str(cursor).startswith(prefix), (
            f"游标被借给了另一套筛选集合：{cursor!r} 拿去问 scope={scope!r}")
        return int(str(cursor)[len(prefix):])


class _NoEntryRevisionStore(_GatedStore):
    """`revise` 成功提交但服务端回执缺 `entry`（旧契约边界）。"""

    def _mutate(self, params):
        reply = super()._mutate(params)
        if params.get("operation") == "revise":
            reply = dict(reply)
            reply.pop("entry", None)
        return reply


def _draft_file(tmp_path) -> Path:
    return Path(tmp_path) / "memory" / "revise-drafts.json"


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


def _destroy(widget, host, budget: float = 5.0) -> None:
    """真实关闭并等 Qt 把宿主和记忆页控件销毁（不是只 hide）。"""
    gone = threading.Event()
    widget.widget.destroyed.connect(lambda *_args: gone.set())
    host.close()
    host.deleteLater()
    widget.widget.deleteLater()
    app = _qapp()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline and not gone.is_set():
        app.processEvents()
        for receiver in (host, widget.widget):
            if shiboken6.isValid(receiver):
                QCoreApplication.sendPostedEvents(receiver, QEvent.Type.DeferredDelete)
        app.processEvents()
        time.sleep(0.005)
    assert gone.is_set(), "记忆页控件没有真正销毁（关窗回归不成立）"


def test_external_writer_bump_is_not_overwritten_by_queued_revise():
    store = _GatedStore([
        _entry("mem:1", text="第一条原文"),
        _entry("mem:2", text="第二条原文"),
    ])
    widget = _widget(store)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"revise"}
    try:
        first = _begin_inline_edit(widget, "mem:1")
        first.editor.setText("第一条改过")
        QTest.keyClick(first.editor, Qt.Key.Key_Return)
        assert store.entered.wait(3.0), "第一条修改没有开始"

        second = _begin_inline_edit(widget, "mem:2")
        queued_text = "第二条本地基于第 2 版"
        second.editor.setText(queued_text)
        QTest.keyClick(second.editor, Qt.Key.Key_Return)
        assert widget.page.draft_text(_page_row(widget, "mem:2")) == queued_text
        assert "稍后按顺序保存" in widget.note.text(), widget.note.text()
        # 第一笔还挡在闸上（帧在放行后才进 store.calls）；排队项一个帧都没发。
        assert _frames(store) == []

        # 外部写者在排队期间把 Y 升到 r3（页面还没回读，队列捕获的基线是 r2）。
        store.entries["mem:2"]["text"] = "外部写者改成第 3 版"
        store.entries["mem:2"]["revision"] = 3

        gate.set()
        _wait(widget)
        frames = _frames(store)
        assert [(f["entryId"], f["expectedRevision"]) for f in frames] == [
            ("mem:1", 2)], frames
        assert store.entries["mem:2"]["text"] == "外部写者改成第 3 版"
        row = _page_row(widget, "mem:2")
        assert row.revision == 3, "X 的回读应看到外部写者的第 3 版"
        assert widget.page.draft_text(row) == queued_text, "排队的那一版被丢了"
        assert queued_text in widget.rows_list.texts(), widget.rows_list.texts()
        assert widget.note.isVisibleTo(widget.widget)
        note = widget.note.text()
        assert "第 3 版" in note or "被改过" in note, note
        assert widget.pending_text() == "", widget.pending_text()
    finally:
        _release_all(store)
        _cleanup(widget, host)


@pytest.mark.parametrize("failure", ["conflict", "transport"])
def test_failed_same_row_predecessor_stops_queued_follow_up(failure):
    store = _GatedStore([_entry("mem:1", text="原文")])
    widget = _widget(store)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"revise"}
    try:
        row = _begin_inline_edit(widget, "mem:1")
        row.editor.setText("第一版")
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert store.entered.wait(3.0), "第一版修改没有开始"

        row = _begin_inline_edit(widget, "mem:1")
        row.editor.setText("第二版")
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert widget.page.draft_text(_page_row(widget, "mem:1")) == "第二版"

        if failure == "conflict":
            store.conflict = True
        else:
            store.explode = "connection reset by peer"

        gate.set()
        _wait(widget)
        frames = _frames(store)
        assert len(frames) == 1, f"前一笔{failure}后后续修改被自动重放了：{frames}"
        assert frames[0]["draft"]["text"] == "第一版", frames
        final = _page_row(widget, "mem:1")
        assert widget.page.draft_text(final) == "第二版", "最新一版草稿被丢了"
        assert "第二版" in widget.rows_list.texts(), widget.rows_list.texts()
        note = widget.note.text()
        assert widget.note.isVisibleTo(widget.widget)
        assert "没有自动" in note or "没有成功" in note or "第 7 版" in note, note
    finally:
        _release_all(store)
        _cleanup(widget, host)


def test_queued_edit_survives_real_close_and_is_explicitly_recovered_on_reopen(tmp_path):
    config = types.SimpleNamespace(dir=str(tmp_path))
    store = _GatedStore([
        _entry("mem:1", text="第一条待删除"),
        _entry("mem:2", text="第二条原文"),
    ])
    widget = _widget(store, config=config)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"forget"}
    queued_text = "关窗前已经提示排队的那一版"
    try:
        first_row = widget.rows_list.row_for("mem:1")
        assert first_row is not None and first_row.action_button is not None
        first_row.action_button.click()
        assert store.entered.wait(3.0), "第一笔删除没有开始"

        row = _begin_inline_edit(widget, "mem:2")
        row.editor.setText(queued_text)
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert widget.page.draft_text(_page_row(widget, "mem:2")) == queued_text
        assert "稍后按顺序保存" in widget.note.text(), widget.note.text()

        _destroy(widget, host)
        # 关窗时先不放行第一笔；等控件真正销毁后再让后台写完成。
        gate.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            if any(params.get("operation") == "forget"
                   for method, params in store.calls if method == "memory.mutate"):
                break
            time.sleep(0.005)
        assert store.entries["mem:1"]["status"] == "archived"
    finally:
        _release_all(store)

    reopened = _widget(store, config=config)
    reopened_host = _show(reopened)
    try:
        row = _page_row(reopened, "mem:2")
        assert reopened.page.draft_text(row) == queued_text, "关窗前提示排队的文本没有恢复"
        assert queued_text in reopened.rows_list.texts(), reopened.rows_list.texts()
        assert reopened.note.isVisibleTo(reopened.widget)
        note = reopened.note.text()
        assert "恢复" in note and "草稿" in note, note
        frames_before = [f for f in _frames(store) if f.get("entryId") == "mem:2"]
        assert frames_before == [], f"重开不该自动提交旧基线的草稿：{frames_before}"

        shown = reopened.rows_list.row_for("mem:2")
        assert shown is not None
        QTest.mouseDClick(shown.text_label, Qt.MouseButton.LeftButton)
        assert shown.editor is not None
        committed_text = "重开后确认保存的那一版"
        shown.editor.setText(committed_text)
        QTest.keyClick(shown.editor, Qt.Key.Key_Return)
        _wait(reopened)
        frames = [f for f in _frames(store) if f.get("entryId") == "mem:2"]
        assert len(frames) == 1, frames
        assert frames[0]["expectedRevision"] == 2, frames
        assert store.entries["mem:2"]["text"] == committed_text
        assert reopened.page.draft_text(_page_row(reopened, "mem:2")) == committed_text
        assert not reopened.page.has_draft(_page_row(reopened, "mem:2"))
        draft_file = Path(tmp_path) / "memory" / "revise-drafts.json"
        assert not draft_file.exists() or '"mem:2"' not in draft_file.read_text(
            encoding="utf-8")
    finally:
        _cleanup(reopened, reopened_host)


def test_scope_mismatch_and_readonly_recovered_drafts_stay_on_disk_with_visible_reason(
        tmp_path):
    config = types.SimpleNamespace(dir=str(tmp_path))
    store = _GatedStore([
        _entry("mem:1", scope="workspace", scopeId="ws:one", text="工作区原文"),
        _entry("mem:2", text="个人原文"),
        _entry("mem:3", text="第三条待删除"),
    ])
    widget = _widget(store, config=config)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"forget"}
    queued_scope = "工作区排队稿"
    queued_readonly = "个人排队稿"
    try:
        third = widget.rows_list.row_for("mem:3")
        assert third is not None and third.action_button is not None
        third.action_button.click()
        assert store.entered.wait(3.0)

        row = _begin_inline_edit(widget, "mem:1")
        row.editor.setText(queued_scope)
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        row = _begin_inline_edit(widget, "mem:2")
        row.editor.setText(queued_readonly)
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert widget.page.draft_text(_page_row(widget, "mem:1")) == queued_scope
        assert widget.page.draft_text(_page_row(widget, "mem:2")) == queued_readonly

        _destroy(widget, host)
        gate.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            if store.entries["mem:3"].get("status") == "archived":
                break
            time.sleep(0.005)
        assert store.entries["mem:3"]["status"] == "archived"
    finally:
        _release_all(store)

    # 重开前：mem:1 的作用域变了；mem:2 变成只读（外部来源）。
    store.entries["mem:1"]["scope"] = "user"
    store.entries["mem:1"]["scopeId"] = "profile:one"
    store.entries["mem:2"]["origin"] = "external_agent"

    reopened = _widget(store, config=config)
    reopened_host = _show(reopened)
    try:
        row1 = _page_row(reopened, "mem:1")
        row2 = _page_row(reopened, "mem:2")
        assert reopened.page.draft_text(row1) == "工作区原文"
        assert reopened.page.draft_text(row2) == "个人原文"
        assert queued_scope not in reopened.rows_list.texts()
        assert queued_readonly not in reopened.rows_list.texts()
        assert reopened.note.isVisibleTo(reopened.widget)
        note = reopened.note.text()
        assert "作用域" in note and "保留" in note, note
        assert "只读" in note and "保留" in note, note
        persisted = _draft_file(tmp_path).read_text(encoding="utf-8")
        assert "mem:1" in persisted and queued_scope in persisted, persisted
        assert "mem:2" in persisted and queued_readonly in persisted, persisted
    finally:
        _cleanup(reopened, reopened_host)


def test_load_more_rematches_persisted_draft_for_the_next_page(tmp_path):
    config = types.SimpleNamespace(dir=str(tmp_path))
    store = _PagedGatedStore([
        _entry("mem:1", text="第一条原文"),
        _entry("mem:2", text="第二条原文"),
        _entry("mem:3", text="第三条原文"),
        _entry("mem:4", text="第四条原文"),
    ])
    widget = _widget(store, config=config, limit=2)
    host = _show(widget)
    gate = threading.Event()
    queued_text = "第二页排在队里的那一版"
    try:
        assert widget.rows_list.count() == 2
        widget.more.click()
        _wait(widget)
        assert widget.rows_list.count() == 4

        store.gates = [gate]
        store.gated_operations = {"revise"}
        first = _begin_inline_edit(widget, "mem:1")
        first.editor.setText("第一条改过")
        QTest.keyClick(first.editor, Qt.Key.Key_Return)
        assert store.entered.wait(3.0)

        row = _begin_inline_edit(widget, "mem:3")
        row.editor.setText(queued_text)
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert widget.page.draft_text(_page_row(widget, "mem:3")) == queued_text
        assert "稍后按顺序保存" in widget.note.text(), widget.note.text()

        _destroy(widget, host)
        gate.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            if store.entries["mem:1"]["text"] == "第一条改过":
                break
            time.sleep(0.005)
        assert store.entries["mem:1"]["text"] == "第一条改过"
    finally:
        _release_all(store)

    reopened = _widget(store, config=config, limit=2)
    reopened_host = _show(reopened)
    try:
        assert reopened.rows_list.row_for("mem:3") is None, "首屏不该有第二页的行"
        persisted = _draft_file(tmp_path).read_text(encoding="utf-8")
        assert "mem:3" in persisted and queued_text in persisted, persisted

        assert not reopened.more.isHidden()
        reopened.more.click()
        _wait(reopened)
        assert reopened.rows_list.row_for("mem:3") is not None
        row = _page_row(reopened, "mem:3")
        assert reopened.page.draft_text(row) == queued_text, "加载更多后没有匹配恢复记录"
        assert queued_text in reopened.rows_list.texts(), reopened.rows_list.texts()
        assert reopened.note.isVisibleTo(reopened.widget)
        assert "恢复" in reopened.note.text(), reopened.note.text()
    finally:
        _cleanup(reopened, reopened_host)


def test_recovered_draft_can_be_confirmed_as_is_with_current_revision(tmp_path):
    config = types.SimpleNamespace(dir=str(tmp_path))
    store = _GatedStore([
        _entry("mem:1", text="第一条待删除"),
        _entry("mem:2", text="第二条原文"),
    ])
    widget = _widget(store, config=config)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"forget"}
    queued_text = "恢复后一字不改直接确认的那版"
    try:
        first = widget.rows_list.row_for("mem:1")
        first.action_button.click()
        assert store.entered.wait(3.0)
        row = _begin_inline_edit(widget, "mem:2")
        row.editor.setText(queued_text)
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert "稍后按顺序保存" in widget.note.text(), widget.note.text()
        _destroy(widget, host)
        gate.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            if store.entries["mem:1"].get("status") == "archived":
                break
            time.sleep(0.005)
        assert store.entries["mem:1"]["status"] == "archived"
    finally:
        _release_all(store)

    # 外部写者把第 2 条升到 r3：重开确认草稿必须使用页面当前 revision 的 CAS。
    store.entries["mem:2"]["text"] = "外部写者改成第三版"
    store.entries["mem:2"]["revision"] = 3

    reopened = _widget(store, config=config)
    reopened_host = _show(reopened)
    try:
        row = _page_row(reopened, "mem:2")
        assert row.revision == 3
        assert reopened.page.draft_text(row) == queued_text
        shown = reopened.rows_list.row_for("mem:2")
        assert shown is not None
        QTest.mouseDClick(shown.text_label, Qt.MouseButton.LeftButton)
        assert shown.editor is not None
        assert shown.editor.text() == queued_text
        QTest.keyClick(shown.editor, Qt.Key.Key_Return)
        _wait(reopened)
        frames = [frame for frame in _frames(store) if frame.get("entryId") == "mem:2"]
        assert len(frames) == 1, f"原样确认没有发出 revise：{frames}"
        assert frames[0]["expectedRevision"] == 3, frames
        assert frames[0]["draft"]["text"] == queued_text, frames
        assert store.entries["mem:2"]["text"] == queued_text
        assert not reopened.page.has_draft(_page_row(reopened, "mem:2"))
        persisted = (_draft_file(tmp_path).read_text(encoding="utf-8")
                     if _draft_file(tmp_path).exists() else "")
        assert '"mem:2"' not in persisted, persisted
    finally:
        _cleanup(reopened, reopened_host)


def test_committed_receipt_without_entry_revision_keeps_draft_and_says_unknown_version():
    store = _NoEntryRevisionStore([_entry("mem:1", text="原文")])
    widget = _widget(store)
    host = _show(widget)
    gate = threading.Event()
    store.gates = [gate]
    store.gated_operations = {"revise"}
    try:
        row = _begin_inline_edit(widget, "mem:1")
        row.editor.setText("第一版")
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert store.entered.wait(3.0)

        row = _begin_inline_edit(widget, "mem:1")
        row.editor.setText("第二版")
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        assert widget.page.draft_text(_page_row(widget, "mem:1")) == "第二版"

        gate.set()
        _wait(widget)
        frames = _frames(store)
        assert len(frames) == 1, f"未知版本时后续修改不该自动重放：{frames}"
        assert store.entries["mem:1"]["text"] == "第一版"
        final = _page_row(widget, "mem:1")
        assert widget.page.draft_text(final) == "第二版", "未知版本时草稿被丢了"
        assert "第二版" in widget.rows_list.texts(), widget.rows_list.texts()
        assert widget.note.isVisibleTo(widget.widget)
        note = widget.note.text()
        assert "上一笔修改没有成功" not in note, note
        assert "版本" in note and "重新提交" in note, note
    finally:
        _release_all(store)
        _cleanup(widget, host)
