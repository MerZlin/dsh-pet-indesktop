# -*- coding: utf-8 -*-
"""UI 专项 S3：记忆页的正文优先、焦点/选中保留、空回收隐藏与角色隔离。

判据来自 `设计文档 S3`：
* 已有正文优先，来源、范围和时间在次行；
* 搜索、加载更多、新增与回收（移入/恢复/撤销）保持选中与焦点；
* 空回收站隐藏；
* 个人/工作区/角色数据不混；
* 现有存储与撤销语义不变。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


def _settle(app):
    for _ in range(3):
        app.processEvents()


def _wait(widget, budget: float = 5.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")
    _settle(QApplication.instance())


def _entry(entry_id: str = "mem:1", **overrides) -> dict:
    entry = {
        "id": entry_id,
        "scope": "user",
        "scopeId": "profile:one",
        "kind": "fact",
        "text": "这个仓库用 pytest -q 就够",
        "status": "active",
        "review": "fresh",
        "revision": 2,
        "origin": "explicit_user",
        "pinned": False,
        "sourceRefs": [{"engine": "harness", "sessionId": "s1"}],
        "observedAt": "2026-11-16T08:00:00.000Z",
    }
    entry.update(overrides)
    if entry.get("scope") == "workspace" and "scopeId" not in overrides:
        entry["scopeId"] = "ws:one"
    return entry


class _Store:
    """可翻页、可修改、可模拟读失败与跨角色泄漏的假记忆服务端。"""

    instance_facts = None

    def __init__(self, entries=None, *, limit_cursor: bool = True,
                 leak_persona: bool = False):
        self.entries = {entry["id"]: dict(entry) for entry in (entries or [])}
        self.calls: list[tuple[str, dict]] = []
        self.next_cursor = limit_cursor
        self.fail_queries = False
        self.fail_cursor = False
        self.leak_persona = leak_persona
        self._seq = 0

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceRoot": "",
                    "workspaceId": "ws:one"}
        if method == "memory.query":
            if self.fail_queries:
                raise RuntimeError("memory backend unavailable")
            if payload.get("cursor") and self.fail_cursor:
                raise ConnectionError("transport closed")
            return self._query(payload)
        if method == "memory.mutate":
            return self._mutate(payload)
        if method == "memory.observeFiles":
            return {"kind": "memoryObserve", "marked": 0, "entries": []}
        raise AssertionError(f"记忆页不该发 {method}")

    def _query(self, params) -> dict:
        scope = params.get("scope")
        if scope == "workspace" and params.get("workspaceId") != "ws:one":
            return {"kind": "memoryQuery", "entries": [], "truncated": 0, "scopes": []}
        rows = [dict(entry) for entry in self.entries.values() if entry["scope"] == scope]
        if self.leak_persona and scope in ("user", "workspace"):
            rows.extend(dict(entry) for entry in self.entries.values()
                        if entry["scope"] in ("persona", "session"))
        limit = max(1, int(params.get("limit") or 0))
        start = self._offset(params.get("cursor"), scope)
        window = rows[start:start + limit]
        truncated = max(0, len(rows) - start - limit)
        reply = {"kind": "memoryQuery", "entries": window,
                 "truncated": truncated, "scopes": [scope]}
        if self.next_cursor:
            reply["nextCursor"] = f"cur:{scope}:{start + limit}" if truncated else None
        return reply

    @staticmethod
    def _offset(cursor, scope) -> int:
        if not cursor:
            return 0
        prefix = f"cur:{scope}:"
        assert str(cursor).startswith(prefix), (cursor, scope)
        return int(str(cursor)[len(prefix):])

    def _mutate(self, params) -> dict:
        operation = params.get("operation")
        if operation == "add":
            draft = dict(params.get("draft") or {})
            self._seq += 1
            new_id = f"mem:new{self._seq}"
            entry = _entry(
                new_id,
                scope=draft.get("scope", "user"),
                scopeId=draft.get("scopeId") or ("profile:one" if draft.get("scope") == "user" else "ws:one"),
                kind=draft.get("kind", "fact"),
                text=draft.get("text", ""),
                revision=1,
                origin=draft.get("origin") or "explicit_user",
                sourceRefs=draft.get("sourceRefs") or [],
                observedAt=draft.get("observedAt") or "2026-11-16T08:00:00.000Z",
            )
            self.entries[new_id] = entry
            return {"kind": "memoryMutation", "outcome": "applied", "entry": dict(entry)}
        entry = self.entries[params["entryId"]]
        expected = params.get("expectedRevision")
        if expected is not None and int(expected) != int(entry["revision"]):
            return {"kind": "memoryMutation", "outcome": "conflict",
                    "currentRevision": entry["revision"], "entry": dict(entry)}
        if operation == "forget":
            entry["status"] = "archived"
            entry["retainUntil"] = "2026-12-17T00:00:00.000Z"
        elif operation == "restore":
            entry["status"] = "active"
            entry["retainUntil"] = None
        elif operation == "revise":
            draft = params.get("draft") or {}
            entry["text"] = draft.get("text", entry["text"])
            entry["kind"] = draft.get("kind", entry["kind"])
        else:
            raise AssertionError(f"记忆页发了不该发的动作 {operation}")
        entry["revision"] = int(entry["revision"]) + 1
        return {"kind": "memoryMutation", "outcome": "applied", "entry": dict(entry)}


def _widget(store, *, size=(940, 680)):
    from pet.assistant import memory_page
    from pet.assistant.memory_page import MemoryPage, MemoryWidget

    page = MemoryPage(store)
    widget = MemoryWidget(page)
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(widget.widget)
    host.resize(*size)
    host.show()
    _settle(QApplication.instance())
    _wait(widget)
    widget._test_host = host
    return widget


def _close(widget):
    host = getattr(widget, "_test_host", None)
    if host is not None:
        host.close()
        host.deleteLater()
    widget.widget.deleteLater()
    _settle(QApplication.instance())


def _queries(store):
    return [params for method, params in store.calls if method == "memory.query"]


# ---------------------------------------------------------------------------
# 1. 搜索无匹配与空库、读失败分开
# ---------------------------------------------------------------------------


def test_search_no_match_is_not_reported_as_the_empty_library_sentence(app):
    store = _Store([_entry("mem:1", text="这个仓库用 pytest 就够"),
                    _entry("mem:2", text="报告先给结论")])
    widget = _widget(store)
    try:
        widget.search.setText("完全不存在的词")
        _settle(app)
        assert widget.rows_list.count() == 0
        assert widget.empty_label.isVisibleTo(widget.widget), "搜索无匹配时没有任何说明"
        text = widget.empty_label.text()
        assert "没有匹配" in text and "完全不存在的词" in text, text
        assert "还没有记忆" not in text, f"搜索无匹配被说成了空库：{text}"
        # 空库仍然是另一句话
        empty_store = _Store([])
        empty_widget = _widget(empty_store)
        try:
            assert "还没有记忆" in empty_widget.empty_label.text()
        finally:
            _close(empty_widget)
    finally:
        _close(widget)


def test_read_failure_is_visible_and_keeps_search_focus(app):
    store = _Store([_entry("mem:1")])
    widget = _widget(store)
    try:
        widget.search.setFocus()
        widget.search.setText("pytest")
        _settle(app)
        store.fail_queries = True
        widget.reload()
        _settle(app)
        _wait(widget)
        assert widget.problem_row.isVisibleTo(widget.widget)
        assert "记忆这会儿读不到" in widget.problem_label.text()
        assert not widget.empty_label.isVisibleTo(widget.widget), "读失败不许同时说空库/无匹配"
        assert widget.search.hasFocus(), "重读失败把搜索框焦点抢走了"
    finally:
        _close(widget)


# ---------------------------------------------------------------------------
# 2. 长正文与正文优先的阅读顺序
# ---------------------------------------------------------------------------


def test_long_body_wraps_and_meta_stays_below_without_clipping(app):
    long_text = "这是一条很长的记忆正文，" * 60 + "末尾标记"
    store = _Store([_entry("mem:long", text=long_text)])
    widget = _widget(store, size=(860, 580))
    try:
        row = widget.rows_list.row_widget(0)
        assert row is not None
        assert row.text_label.text() == long_text, "长正文被截断了"
        label = row.text_label
        meta = row.meta_label
        needed = label.heightForWidth(label.width())
        assert label.height() >= needed - 2, (label.height(), needed, label.width())
        assert meta.geometry().top() >= label.geometry().bottom(), (
            label.geometry().getRect(), meta.geometry().getRect())
        assert meta.geometry().bottom() < row.height(), (
            meta.geometry().getRect(), row.height())
        assert row.height() > 48, "长正文没有把行撑高"
        assert row.action_button is not None
        assert row.action_button.geometry().left() >= row.copy.geometry().right(), (
            row.action_button.geometry().getRect(), row.copy.geometry().getRect())
    finally:
        _close(widget)


def test_body_is_first_and_meta_reads_scope_origin_time(app):
    store = _Store([_entry("mem:1")])
    widget = _widget(store)
    try:
        row = widget.rows_list.row_widget(0)
        assert row.geometry().top() < row.meta_label.geometry().top()
        assert row.text_label.font().pixelSize() > row.meta_label.font().pixelSize()
        meta = row.meta_label.text()
        scope_at = meta.index("个人（跨项目）")
        origin_at = meta.index("你说过")
        time_at = meta.index("月")
        assert scope_at < origin_at < time_at, meta
    finally:
        _close(widget)


# ---------------------------------------------------------------------------
# 3. 空回收站隐藏（含搜索把回收行筛掉）
# ---------------------------------------------------------------------------


def test_trash_group_hides_when_empty_or_excluded_by_search(app):
    store = _Store([
        _entry("mem:1", text="保留的条目"),
        _entry("mem:2", text="已删除的条目", status="archived",
               retainUntil="2026-12-17T00:00:00.000Z"),
    ])
    widget = _widget(store)
    try:
        assert widget.trash_group.isVisibleTo(widget.widget)
        widget.search.setText("保留")
        _settle(app)
        assert widget.trash_list.count() == 0
        assert not widget.trash_group.isVisibleTo(widget.widget), (
            "搜索筛掉回收行后还挂着一个空回收组")
        widget.search.setText("")
        _settle(app)
        assert widget.trash_group.isVisibleTo(widget.widget)
        assert widget.trash_list.count() == 1
    finally:
        _close(widget)


# ---------------------------------------------------------------------------
# 4. 搜索 / 加载更多 / 新增 / 回收 保持选中与焦点
# ---------------------------------------------------------------------------


def test_search_and_load_more_keep_selection_and_focus(app):
    store = _Store([_entry(f"mem:{index}", text=f"pytest 第 {index} 条")
                    for index in range(250)])
    widget = _widget(store)
    try:
        first = widget.rows_list.row_for("mem:1")
        first.action_button.setFocus()
        _settle(app)
        assert widget.selected_entry_id() == "mem:1"
        assert first.is_selected()

        widget.search.setFocus()
        widget.search.setText("pytest")
        _settle(app)
        assert widget.search.hasFocus()
        assert widget.selected_entry_id() == "mem:1"
        assert widget.rows_list.row_for("mem:1").is_selected()

        widget.search.setText("")
        _settle(app)
        widget.more.setFocus()
        widget.more.click()
        _settle(app)
        _wait(widget)
        assert widget.more.isVisibleTo(widget.widget)
        assert widget.more.hasFocus(), "加载更多把焦点从按钮上丢了"
        assert widget.selected_entry_id() == "mem:1", "加载更多把选中行丢了"
        row = widget.rows_list.row_for("mem:1")
        assert row is not None and row.is_selected()
    finally:
        _close(widget)


def test_load_more_hiding_its_button_moves_focus_into_results(app):
    store = _Store([_entry(f"mem:{index}", text=f"pytest 第 {index} 条")
                    for index in range(120)])
    widget = _widget(store)
    try:
        widget.more.setFocus()
        widget.more.click()
        _settle(app)
        _wait(widget)
        assert widget.more.isHidden()
        focused = QApplication.focusWidget()
        assert focused is not None and focused.isVisible(), "按钮收起后焦点悬空了"
        assert widget.widget.isAncestorOf(focused), (
            f"焦点跑出记忆页：{focused!r}")
    finally:
        _close(widget)


def test_adding_keeps_input_focus_and_selected_row(app):
    store = _Store([_entry("mem:1"), _entry("mem:2", text="第二条")])
    widget = _widget(store)
    try:
        widget.rows_list.row_for("mem:1").action_button.setFocus()
        _settle(app)
        widget.new_text.setFocus()
        widget.new_text.setText("记住这条新事实")
        QTest.keyClick(widget.new_text, Qt.Key.Key_Return)
        _settle(app)
        _wait(widget)
        assert any(row.text == "记住这条新事实" for row in widget.page.rows())
        assert widget.new_text.hasFocus(), "新增完成把输入焦点抢走了"
        assert widget.new_text.text() == "", "新增成功没有清空输入"
        assert widget.selected_entry_id() == "mem:1"
        assert widget.rows_list.row_for("mem:1").is_selected()
    finally:
        _close(widget)


def test_delete_and_restore_keep_selection_and_a_reachable_focus(app):
    store = _Store([_entry("mem:1"), _entry("mem:2", text="第二条")])
    widget = _widget(store)
    try:
        button = widget.rows_list.row_for("mem:1").action_button
        button.setFocus()
        _settle(app)
        QTest.keyClick(button, Qt.Key.Key_Space)
        _settle(app)
        _wait(widget)
        assert widget.selected_entry_id() == "mem:1"
        assert not widget.trash_group.detail_open(), "移入回收站后默认仍应收起"
        assert widget.trash_group.isVisibleTo(widget.widget)
        focused = QApplication.focusWidget()
        assert focused is widget.trash_group.disclosure, (
            f"删除后焦点没有落到回收站入口：{focused!r}")
        assert focused.isVisible()

        # 展开回收站：选中的那一行仍在
        QTest.keyClick(focused, Qt.Key.Key_Space)
        _settle(app)
        trash_row = widget.trash_list.row_for("mem:1")
        assert trash_row is not None and trash_row.is_selected(), "回收站里的选中行丢了"

        restore = trash_row.action_button
        restore.setFocus()
        _settle(app)
        QTest.keyClick(restore, Qt.Key.Key_Space)
        _settle(app)
        _wait(widget)
        live_row = widget.rows_list.row_for("mem:1")
        assert live_row is not None and live_row.is_selected()
        assert widget.selected_entry_id() == "mem:1"
        assert QApplication.focusWidget() is live_row.action_button, (
            f"恢复后焦点没有回到原行：{QApplication.focusWidget()!r}")
    finally:
        _close(widget)


def test_undo_keeps_selection_and_focus_on_the_restored_row(app):
    store = _Store([_entry("mem:1")])
    widget = _widget(store)
    try:
        button = widget.rows_list.row_for("mem:1").action_button
        button.setFocus()
        QTest.keyClick(button, Qt.Key.Key_Space)
        _settle(app)
        _wait(widget)
        widget.undo_button.setFocus()
        _settle(app)
        QTest.keyClick(widget.undo_button, Qt.Key.Key_Space)
        _settle(app)
        _wait(widget)
        live_row = widget.rows_list.row_for("mem:1")
        assert live_row is not None and live_row.is_selected()
        assert widget.selected_entry_id() == "mem:1"
        assert QApplication.focusWidget() is live_row.action_button, (
            f"撤销后焦点没有回到恢复的行：{QApplication.focusWidget()!r}")
    finally:
        _close(widget)


# ---------------------------------------------------------------------------
# 5. 跨角色 / 作用域不混
# ---------------------------------------------------------------------------


def test_persona_rows_and_other_characters_never_mix(app):
    store_a = _Store([
        _entry("mem:a", text="角色 A 的个人事实", scope="user"),
        _entry("mem:pa", text="角色 A 的私事", scope="persona",
               scopeId="persona:char-a"),
        _entry("mem:sa", text="角色 A 的会话事实", scope="session",
               scopeId="session:a"),
    ], leak_persona=True)
    store_b = _Store([
        _entry("mem:b", text="角色 B 的工作区事实", scope="workspace"),
        _entry("mem:pb", text="角色 B 的私事", scope="persona",
               scopeId="persona:char-b"),
    ], leak_persona=True)
    a = _widget(store_a)
    b = _widget(store_b)
    try:
        assert a.rows_list.texts() == ["角色 A 的个人事实"]
        assert b.rows_list.texts() == ["角色 B 的工作区事实"]
        assert "角色 A 的私事" not in a.rows_list.texts()
        assert "角色 B 的私事" not in b.rows_list.texts()
        assert "角色 A 的私事" not in a.page.describe()
        assert "角色 B 的私事" not in b.page.describe()

        assert {params.get("scope") for params in _queries(store_a)} \
            <= {"user", "workspace"}
        assert {params.get("scope") for params in _queries(store_b)} \
            <= {"user", "workspace"}
        choices = [a.new_scope.itemData(i) for i in range(a.new_scope.count())]
        assert set(choices) <= {"user", "workspace"}, choices

        # A 的选中与删除只落在 A 的店里，B 的列表/选中不受影响
        a.rows_list.row_for("mem:a").action_button.setFocus()
        _settle(app)
        a.rows_list.row_for("mem:a").action_button.click()
        _settle(app)
        _wait(a)
        assert store_a.entries["mem:a"]["status"] == "archived"
        assert "mem:a" not in store_b.entries
        assert b.rows_list.texts() == ["角色 B 的工作区事实"]
        assert b.selected_entry_id() == ""
        assert b.rows_list.row_for("mem:b").is_selected() is False
    finally:
        _close(a)
        _close(b)
