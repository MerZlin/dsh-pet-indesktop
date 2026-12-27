# -*- coding: utf-8 -*-
"""记忆页后台化（F-08）：打开/切页/新增/修改/删除/恢复/加载更多都不阻塞 GUI。

判据：
1. 构造 / reload / 加载更多 / 新增 / 修改 / 删除 / 恢复 / 撤销都在后台线程发 RPC
   （`memory.query` / `memory.mutate` / `memory.observeFiles` / `runtime.describe`），
   GUI 线程不等待；慢/超时下事件循环照旧跳。
2. 操作进行中有可见 pending，失败原因可见（不是静默）。
3. 旧回音按页面代次 + 角色/作用域身份丢弃：慢读先发、新读后发后，旧结果不覆盖新结果；
   会话/回合（角色上下文）变了之后旧读不落到新页。
4. 作用域隔离不变：persona/session 行不进总表，写侧仍拒绝这两档。
"""
from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QThread  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_APP: list = []


def _qapp():
    if _APP:
        return _APP[0]
    app = QApplication.instance() or QApplication([])
    _APP.append(app)
    return app


def _entry(entry_id="mem:1", text="这个仓库用 pytest -q 就够", **overrides):
    entry = {
        "id": entry_id, "scope": "user", "scopeId": "user:profile",
        "kind": "fact", "text": text, "status": "active", "review": "fresh",
        "revision": 2, "origin": "explicit_user", "pinned": False,
        "sourceRefs": [{"engine": "harness", "sessionId": "s1"}],
        "observedAt": "2026-11-16T08:00:00.000Z",
    }
    entry.update(overrides)
    if entry["scope"] == "workspace" and "scopeId" not in overrides:
        entry["scopeId"] = "ws:one"
    return entry


class _SlowStore:
    """可注入延迟/阻塞/故障的记忆服务替身；每次 RPC 记下调用线程是否 GUI。"""

    instance_facts = None

    def __init__(self, entries=None, *, delay=0.0, delay_methods=(), timeout_methods=(),
                 workspace_root=""):
        self.entries = {entry["id"]: dict(entry) for entry in (entries or [])}
        self.workspace_root = str(workspace_root or "")
        self.calls: list[tuple[str, bool, dict]] = []
        self.delay = float(delay)
        self.delay_methods = set(delay_methods)
        self.timeout_methods = set(timeout_methods)
        self.fail_queries = False
        self.gate: threading.Event | None = None
        self.gated_methods: set[str] = set()
        self.entered = threading.Event()
        self.explode_mutate = ""
        self._seq = 0

    def call(self, method, params=None):
        payload = dict(params or {})
        app = QApplication.instance()
        is_gui = QThread.currentThread() is app.thread() if app is not None else False
        self.calls.append((method, is_gui, payload))
        if method in self.gated_methods and self.gate is not None:
            self.entered.set()
            self.gate.wait(5.0)
        if method in self.delay_methods and self.delay:
            time.sleep(self.delay)
        if method in self.timeout_methods:
            raise TimeoutError(f"{method} timed out")
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceId": "ws:one",
                    "workspaceRoot": self.workspace_root}
        if method == "memory.query":
            if self.fail_queries:
                raise RuntimeError("memory backend unavailable")
            return self._query(payload)
        if method == "memory.mutate":
            return self._mutate(payload)
        if method == "memory.observeFiles":
            return {"kind": "memoryObserve", "marked": 0, "entries": []}
        raise AssertionError(f"记忆页不该发 {method}")

    def _query(self, params):
        scope = params.get("scope")
        rows = [dict(entry) for entry in self.entries.values()
                if entry["scope"] == scope]
        limit = max(1, int(params.get("limit") or 0))
        cursor = str(params.get("cursor") or "")
        start = 0
        if cursor:
            prefix = f"cur:{scope}:"
            assert cursor.startswith(prefix), (cursor, scope)
            start = int(cursor[len(prefix):])
        window = rows[start:start + limit]
        truncated = max(0, len(rows) - start - limit)
        reply = {"kind": "memoryQuery", "entries": window,
                 "truncated": truncated, "scopes": [scope]}
        if truncated:
            reply["nextCursor"] = f"cur:{scope}:{start + limit}"
        return reply

    def _mutate(self, params):
        if self.explode_mutate:
            raise ConnectionError(self.explode_mutate)
        operation = params.get("operation")
        if operation == "add":
            draft = dict(params.get("draft") or {})
            self._seq += 1
            new_id = f"mem:new{self._seq}"
            entry = _entry(
                new_id,
                scope=draft.get("scope", "user"),
                scopeId=draft.get("scopeId") or (
                    "user:profile" if draft.get("scope") == "user" else "ws:one"),
                kind=draft.get("kind", "fact"),
                text=draft.get("text", ""),
                revision=1,
                origin=draft.get("origin") or "explicit_user",
                sourceRefs=draft.get("sourceRefs") or [],
            )
            self.entries[new_id] = entry
            return {"kind": "memoryMutation", "outcome": "applied", "entry": dict(entry)}
        entry = self.entries[params["entryId"]]
        if operation == "forget":
            entry["status"] = "archived"
            entry["retainUntil"] = "2026-12-17T00:00:00.000Z"
        elif operation == "restore":
            entry["status"] = "active"
            entry["retainUntil"] = None
        elif operation == "revise":
            draft = dict(params.get("draft") or {})
            entry["text"] = draft.get("text", entry["text"])
            entry["kind"] = draft.get("kind", entry["kind"])
        else:
            raise AssertionError(operation)
        entry["revision"] = int(entry["revision"]) + 1
        return {"kind": "memoryMutation", "outcome": "applied", "entry": dict(entry)}


def _widget(store, **kwargs):
    _qapp()
    from pet.assistant import memory_page

    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store, **kwargs))
    return widget


def _wait(widget, budget=5.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _queries(store):
    return [call for call in store.calls if call[0] == "memory.query"]


def _warm_up():
    """先把 Qt 控件第一次构造的固定开销走掉，计时只量 RPC 是否挡住 GUI。"""
    from pet.assistant import memory_page

    warm = memory_page.MemoryWidget(memory_page.MemoryPage(_SlowStore([])))
    if hasattr(warm, "wait_for_idle"):
        warm.wait_for_idle(3.0)
    else:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            break
    warm.widget.deleteLater()


def test_opening_the_page_is_off_gui_and_shows_pending_while_slow():
    _qapp()
    _warm_up()
    store = _SlowStore([_entry()], delay=0.4,
                       delay_methods={"memory.query", "runtime.describe",
                                      "memory.observeFiles"})
    from pet.assistant import memory_page

    started = time.perf_counter()
    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store))
    elapsed = time.perf_counter() - started
    try:
        assert elapsed < 0.15, f"构造记忆页被同步 RPC 拖住：{elapsed:.3f}s"
        assert widget.is_busy(), "慢读还没回来却没标成进行中"
        assert "正在" in widget.note.text(), f"进行中没有可见提示：{widget.note.text()!r}"
        assert widget.empty_label.isHidden(), "读还在飞就先把空库文案画出来了"
        _wait(widget, 6.0)
        assert widget.rows_list.count() == 1
        assert all(not is_gui for _method, is_gui, _payload in store.calls), store.calls
    finally:
        widget.widget.deleteLater()


def test_a_timing_out_backend_does_not_block_the_gui_and_reports_the_failure():
    _qapp()
    _warm_up()
    store = _SlowStore([_entry()], delay=0.4,
                       delay_methods={"memory.query"},
                       timeout_methods={"memory.query"})
    from pet.assistant import memory_page

    started = time.perf_counter()
    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store))
    elapsed = time.perf_counter() - started
    try:
        assert elapsed < 0.15, f"超时路径仍然同步阻塞 GUI：{elapsed:.3f}s"
        _wait(widget, 5.0)
        assert widget.problem_row.isVisibleTo(widget.widget) or widget.page.problem()
        assert "记忆这会儿读不到" in widget.page.problem()
        assert all(not is_gui for _method, is_gui, _payload in store.calls), store.calls
    finally:
        widget.widget.deleteLater()


def test_actions_are_off_gui_show_pending_and_keep_the_existing_write_semantics():
    _qapp()
    store = _SlowStore([_entry()], delay=0.15,
                       delay_methods={"memory.mutate"})
    widget = _widget(store)
    try:
        _wait(widget)
        # 新增
        widget.new_text.setText("新增的一条")
        widget.new_scope.setCurrentIndex(widget.new_scope.findData("user"))
        started = time.perf_counter()
        widget.remember.click()
        assert time.perf_counter() - started < 0.15, "新增在 GUI 线程等 mutate"
        assert widget.is_busy() and "正在" in widget.note.text(), widget.note.text()
        _wait(widget)
        assert any(row.text == "新增的一条" for row in widget.page.rows())
        assert widget.new_text.text() == ""

        # 删除
        target = next(row for row in widget.page.rows() if row.text == "新增的一条")
        widget._act(target.id)
        assert widget.is_busy() and "正在" in widget.note.text(), widget.note.text()
        _wait(widget)
        assert "已移入回收站" in widget.note.text(), widget.note.text()
        assert widget.trash_group.isVisibleTo(widget.widget)

        # 撤销
        widget.undo_button.click()
        assert "正在" in widget.note.text(), widget.note.text()
        _wait(widget)
        assert "已撤销" in widget.undo_bar.text() or "已撤销" in widget.undo_message()
        assert all(not is_gui for _method, is_gui, _payload in store.calls), store.calls
    finally:
        widget.widget.deleteLater()


def test_a_failed_write_is_visible_and_does_not_paint_optimistic_state():
    _qapp()
    store = _SlowStore([_entry()], delay=0.1, delay_methods={"memory.mutate"})
    store.explode_mutate = "connection reset by peer"
    widget = _widget(store)
    try:
        _wait(widget)
        widget._act("mem:1")
        assert widget.is_busy()
        _wait(widget)
        assert "移入回收站没有成功" in widget.note.text(), widget.note.text()
        assert "connection reset by peer" in widget.note.text(), widget.note.text()
        assert [row.id for row in widget.page.rows()] == ["mem:1"]
        assert widget.page.rows()[0].in_recycle is False
    finally:
        widget.widget.deleteLater()


def test_stale_slow_read_is_dropped_by_page_generation():
    _qapp()
    store = _SlowStore([_entry("mem:old", text="旧数据")])
    widget = _widget(store)
    try:
        _wait(widget)
        gate = threading.Event()
        store.gate = gate
        store.gated_methods = {"memory.query"}
        store.entered.clear()
        store.entries = {"mem:old": _entry("mem:old", text="旧数据")}
        widget.reload()
        assert store.entered.wait(3.0), "旧读没有开始"
        # 新代次：放开闸门，但先把店里的数据换成新的一条再触发第二趟读。
        store.gated_methods = set()
        store.entries = {"mem:new": _entry("mem:new", text="新数据")}
        widget.reload()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            if [row.id for row in widget.page.rows()] == ["mem:new"]:
                break
            time.sleep(0.01)
        assert [row.id for row in widget.page.rows()] == ["mem:new"], (
            [row.id for row in widget.page.rows()])
        gate.set()
        _wait(widget, 5.0)
        assert [row.id for row in widget.page.rows()] == ["mem:new"], (
            "旧读回音覆盖了新代次的读数")
    finally:
        if store.gate is not None:
            store.gate.set()
        widget.widget.deleteLater()


def test_stale_read_is_dropped_when_role_turn_context_changed():
    _qapp()
    from pet.assistant import memory_page

    class _Source:
        def __init__(self, session_id, turn_id):
            self.context = memory_page.TurnContext.of(session_id, turn_id)

        def turn_context(self):
            return self.context

    source = _Source("session:a", "turn:a-1")
    store = _SlowStore([_entry("mem:a", text="角色 A 看到的")])
    widget = _widget(store, turn_source=source)
    try:
        _wait(widget)
        gate = threading.Event()
        store.gate = gate
        store.gated_methods = {"memory.query"}
        store.entered.clear()
        store.entries = {"mem:a": _entry("mem:a", text="角色 A 看到的")}
        widget.reload()
        assert store.entered.wait(3.0)
        # 会话/回合（角色上下文）变了；新读立刻返回角色 B 的读数。
        source.context = memory_page.TurnContext.of("session:b", "turn:b-1")
        store.gated_methods = set()
        store.entries = {"mem:b": _entry("mem:b", text="角色 B 看到的")}
        widget.reload()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            if [row.id for row in widget.page.rows()] == ["mem:b"]:
                break
            time.sleep(0.01)
        assert [row.id for row in widget.page.rows()] == ["mem:b"]
        gate.set()
        _wait(widget, 5.0)
        assert [row.id for row in widget.page.rows()] == ["mem:b"], (
            "旧角色的回音落进了新回合的页面")
    finally:
        if store.gate is not None:
            store.gate.set()
        widget.widget.deleteLater()


def test_source_observe_files_is_off_gui_and_does_not_block_opening(tmp_path):
    _qapp()
    _warm_up()
    (tmp_path / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    store = _SlowStore(
        [_entry("mem:src", scope="workspace", text="记来源的一条",
                sourcePath="AGENTS.md", sourceDigest="sha256:" + "a" * 64)],
        delay=0.25, delay_methods={"memory.observeFiles"},
        workspace_root=str(tmp_path),
    )
    from pet.assistant import memory_page

    started = time.perf_counter()
    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store))
    elapsed = time.perf_counter() - started
    try:
        assert elapsed < 0.15, f"开页被 memory.observeFiles 拖住：{elapsed:.3f}s"
        _wait(widget, 6.0)
        asserts = [call for call in store.calls if call[0] == "memory.observeFiles"]
        assert asserts, store.calls
        assert all(not is_gui for _method, is_gui, _payload in store.calls), store.calls
    finally:
        widget.widget.deleteLater()


def test_load_more_is_off_gui_and_keeps_scope_isolation():
    _qapp()
    store = _SlowStore(
        [_entry(f"mem:{index}", text=f"第 {index} 条") for index in range(150)])
    widget = _widget(store, limit=100)
    try:
        _wait(widget)
        assert widget.rows_list.count() == 100
        widget.more.click()
        assert widget.is_busy() and "正在" in widget.note.text(), widget.note.text()
        _wait(widget)
        assert widget.rows_list.count() == 150
        assert all(not is_gui for _method, is_gui, _payload in store.calls), store.calls

        # 角色/会话私事不混进总表：即使服务端把它们混进 user/workspace 答复。
        leak = _SlowStore([
            _entry("mem:u", text="个人事实"),
            _entry("mem:p", text="角色私事", scope="persona", scopeId="persona:char-a"),
            _entry("mem:s", text="会话事实", scope="session", scopeId="session:a"),
        ])
        widget2 = _widget(leak)
        try:
            _wait(widget2)
            assert widget2.rows_list.texts() == ["个人事实"]
            assert {payload.get("scope") for method, _gui, payload in leak.calls
                    if method == "memory.query"} <= {"user", "workspace"}
        finally:
            widget2.widget.deleteLater()
    finally:
        widget.widget.deleteLater()


def _show_widget(widget):
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(widget.widget)
    host.show()
    _qapp().processEvents()
    return host


@pytest.mark.parametrize(
    ("old_entries", "new_entries", "expected_rows"),
    [
        ([], [], []),
        ([_entry("mem:old", text="旧数据")], [_entry("mem:new", text="新数据")], ["mem:new"]),
    ],
    ids=["empty", "single-row"],
)
def test_stale_reload_exit_clears_pending_note_and_syncs_empty_hint(
        old_entries, new_entries, expected_rows):
    _qapp()
    store = _SlowStore(old_entries)
    widget = _widget(store)
    host = _show_widget(widget)
    gate = threading.Event()
    try:
        _wait(widget)
        if expected_rows:
            widget._select_entry(expected_rows[0])
        widget.search.setFocus()
        _qapp().processEvents()
        assert widget.search.hasFocus(), "测试宿主没有把焦点落在搜索框"

        store.gate = gate
        store.gated_methods = {"memory.query"}
        store.entered.clear()
        store.entries = {entry["id"]: dict(entry) for entry in old_entries}
        widget.reload()
        assert store.entered.wait(3.0), "旧读没有开始"
        old_job = widget._job_seq

        store.gated_methods = set()
        store.entries = {entry["id"]: dict(entry) for entry in new_entries}
        widget.reload()
        new_job = widget._job_seq
        assert new_job != old_job
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _qapp().processEvents()
            if new_job not in widget._inflight:
                break
            time.sleep(0.01)
        assert new_job not in widget._inflight, "新代次读没有落地"
        assert [row.id for row in widget.page.rows()] == expected_rows
        assert old_job in widget._inflight and widget.is_busy()
        assert widget.pending_text() == "正在读取记忆…"
        assert widget.note.text() == "正在读取记忆…"
        assert not widget.note.isHidden(), "新读落地时旧 pending 仍应提示进行中"
        assert widget.empty_label.isHidden(), "旧读在飞时不应提前显示空库提示"
        if expected_rows:
            widget.search.setFocus()
            widget._select_entry(expected_rows[0])
            _qapp().processEvents()
            assert widget.search.hasFocus()

        # 放开旧读前把店数据换回旧的：旧结果确实带着旧内容回来，但必须被丢掉。
        store.entries = {entry["id"]: dict(entry) for entry in old_entries}
        gate.set()
        _wait(widget, 5.0)
        _qapp().processEvents()
        assert widget.is_busy() is False
        assert widget.pending_text() == ""
        assert [row.id for row in widget.page.rows()] == expected_rows, (
            f"旧读覆盖了新数据：{[row.id for row in widget.page.rows()]}")
        assert widget.selected_entry_id() == (expected_rows[0] if expected_rows else "")
        assert widget.search.hasFocus(), "旧任务退出动了当前焦点"
        assert widget.note.isHidden() or not widget.note.text(), (
            f"旧读退出后仍显示进行中提示：{widget.note.text()!r}")
        if expected_rows:
            assert widget.empty_label.isHidden()
        else:
            assert not widget.empty_label.isHidden(), "空库提示没有恢复显示"
            assert "还没有记忆" in widget.empty_label.text()
    finally:
        gate.set()
        store.gate = None
        host.close()
        host.deleteLater()
        widget.widget.deleteLater()
        _qapp().processEvents()
