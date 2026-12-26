# -*- coding: utf-8 -*-
"""记忆页的"这一轮"归**页面归属的那一侧**（P1，Sol2625 审查 + 主控复现）。

复现过的四个错法（每条都在下面有对应用例）：

1. **同 store 两个窗口串展示**：B 发送后 A 页显示 B 的注入审计。
2. **串事实**：A 新增记忆时把 **B 的会话**写进 `sourceRefs`（不只是显示问题）。
3. **不同 store 错查**：A 页拿 B 的身份去 A 的库里查，读不到自己那一轮。
4. **生产装配拿不到 store 根**：装配给的是 `HarnessConfigLink`，实例事实在
   `link.client()` 后面，`store_root_of` 不 unwrap ⇒ 注入审计永远"没有报出 store 根"。

修法（本文件钉住的就是它）：

* 回合上下文归**已有**的 lane（一份面板一份）与页宿主，页面按归属**拉取**
  （`MemoryPage(turn_source=...)`），进程里**没有**第二个"当前回合"；
* 终态只结束**产生它的那一轮**（`terminalPayload.turnId` 对得上才标 `finished`），
  再对**本面板那一页**发一次可见通知（不是进程级广播、不是轮询）；
* `store_root_of` 一次有界 unwrap 到真实客户端，拿不到就是空串（不猜默认库）。

零活页面不查库、关着的页面不查库——两条 SQL 计数用例分别钉住。
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import os
import sqlite3
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from pet.assistant import memory_page as page_mod  # noqa: E402

#: 进程内那个 QApplication 必须由模块强引用（临时对象会被 GC，控件跟着失效）。
_APP: list = []


def _ensure_app():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not _APP:
        _APP.append(app)
    return _APP[0]


@pytest.fixture(autouse=True)
def _qt_app():
    _ensure_app()
    yield


class _Store:
    """记忆服务的最小面（页面只在真要读/写时调它，且记下每一帧）。"""

    instance_facts = None

    def __init__(self, store_root="", *, workspace_id="ws:one", entries=()):
        self.store_root = str(store_root)
        self.workspace_id = workspace_id
        self.entries = [dict(entry) for entry in entries]
        self.mutations: list[dict] = []

    def call(self, method, params=None):
        payload = dict(params or {})
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceId": self.workspace_id,
                    "workspaceRoot": ""}
        if method == "memory.query":
            scope = payload.get("scope")
            return {"kind": "memoryQuery",
                    "entries": [entry for entry in self.entries if entry["scope"] == scope],
                    "truncated": 0, "scopes": [scope]}
        if method == "memory.mutate":
            self.mutations.append(payload)
            return {"kind": "memoryMutation", "outcome": "applied",
                    "entry": dict(self.entries[0]) if self.entries else None}
        if method == "memory.observeFiles":
            return {"kind": "memoryObserve", "marked": 0, "entries": []}
        raise AssertionError(f"记忆页不该发 {method}")


class _Source:
    """`turn_source` 的最小面：一条可变的"当前回合"（只在被问时读一次内存）。"""

    def __init__(self, session_id="", turn_id="", *, finished=False):
        self.ctx = page_mod.TurnContext.of(session_id, turn_id)
        self.finished = bool(finished)
        self.reads = 0

    def turn_context(self):
        self.reads += 1
        return dataclasses.replace(self.ctx, finished=self.finished)


def _entry(entry_id="mem:1", *, scope="workspace", scope_id="ws:one", text="记着的事"):
    return {
        "id": entry_id, "scope": scope, "scopeId": scope_id, "kind": "fact",
        "text": text, "status": "active", "review": "fresh", "revision": 1,
        "origin": "explicit_user", "pinned": False,
        "observedAt": "2026-11-18T08:00:00.000Z",
        "sourceRefs": [{"engine": "harness"}],
    }


def _store_root_with_audit(tmp_path, name, *, session, turn, refs=("mem:9@3",)):
    """一个只含**那一轮**注入审计的 store 根（真 sqlite，与产品同表同列）。"""
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(root / "harness.sqlite3")
    try:
        connection.execute(
            "CREATE TABLE recovery_audit (audit_id INTEGER PRIMARY KEY, at TEXT, "
            "kind TEXT, detail TEXT)")
        connection.execute(
            "INSERT INTO recovery_audit (at, kind, detail) VALUES (?,?,?)",
            ("2026-11-18T11:00:00.000Z", "memory_injected",
             json.dumps({"turnId": turn, "sessionId": session,
                         "refs": list(refs), "omitted": 0, "scopes": ["workspace"]})))
        connection.commit()
    finally:
        connection.close()
    return str(root)


def _page(connection, *, store_root="", turn_source=None):
    return page_mod.MemoryPage(connection, store_root=store_root,
                               turn_source=turn_source)


def _widget_wait_idle(widget, budget: float = 5.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _widget(page):
    _ensure_app()
    widget = page_mod.MemoryWidget(page)
    _widget_wait_idle(widget)
    return widget


def _counting_reads(monkeypatch):
    """`read_injected` 的调用计数（"这次读了没读"是这一族用例的核心判据）。"""
    reads: list = []
    original = page_mod.read_injected

    def counting(*args, **kwargs):
        reads.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(page_mod, "read_injected", counting)
    return reads


# ---------------------------------------------------------------------------
# 守卫：进程里不许再有第二个"当前回合"
# ---------------------------------------------------------------------------


def test_no_process_wide_turn_slot():
    leftovers = [
        name for name in ("note_turn", "invalidate_turn", "current_turn",
                          "_LAST_TURN", "_LIVE_WIDGETS")
        if hasattr(page_mod, name)
    ]
    assert leftovers == [], (
        f"memory_page 又长出进程级回合广播：{leftovers}——它会把 B 窗口的回合塞给 A 窗口")


# ---------------------------------------------------------------------------
# 同 store 的两个窗口：展示与来源都不许串
# ---------------------------------------------------------------------------


def test_two_windows_on_one_store_never_see_each_others_turn(tmp_path):
    store_root = _store_root_with_audit(
        tmp_path, "shared", session="session:B", turn="turn:B-1")
    a_widget = _widget(_page(_Store(store_root, entries=[_entry("mem:a")]),
                             store_root=store_root, turn_source=_Source()))
    b_widget = _widget(_page(_Store(store_root, entries=[_entry("mem:b")]),
                             store_root=store_root,
                             turn_source=_Source("session:B", "turn:B-1")))

    a_page, b_page = a_widget.page, b_widget.page
    assert b_widget.page is not a_page, "两个窗口必须是两份页面"
    a_page.load()
    b_page.load()

    assert a_page.turn_context() == page_mod.TurnContext(), a_page.turn_context()
    assert a_page.injected().found is False, "A 页拿到了 B 的注入审计"
    assert a_page.turn_note(a_page.rows()[0]) == ""
    assert "session:B" not in a_page.describe(), a_page.describe()

    assert b_page.injected().found is True, b_page.injected().describe()
    assert [ref.entry_id for ref in b_page.injected().refs] == ["mem:9"]


def test_two_windows_on_one_store_never_borrow_a_session_for_new_sources(tmp_path):
    store_root = _store_root_with_audit(
        tmp_path, "shared2", session="session:B", turn="turn:B-1")
    a_conn = _Store(store_root, entries=[_entry("mem:a")])
    a_widget = _widget(_page(a_conn, store_root=store_root,
                             turn_source=_Source("session:A", "turn:A-1")))
    b_widget = _widget(_page(_Store(store_root), store_root=store_root,
                             turn_source=_Source("session:B", "turn:B-1")))
    assert b_widget.page is not a_widget.page

    assert a_widget.page.add("这条是 A 记的", scope="workspace") is True, (
        a_widget.page.action_message())
    frames = [frame for frame in a_conn.mutations if frame.get("operation") == "add"]
    assert frames, "add 没有出帧"
    sessions = [ref.get("sessionId")
                for ref in (frames[-1]["draft"].get("sourceRefs") or [])
                if ref.get("sessionId")]
    assert sessions == ["session:A"], f"新增记忆把 B 的会话记成来源了：{sessions}"


# ---------------------------------------------------------------------------
# 不同 store 的两个窗口：各查各的库
# ---------------------------------------------------------------------------


def test_two_windows_on_different_stores_query_their_own_store_only(tmp_path):
    a_root = _store_root_with_audit(
        tmp_path, "store-a", session="session:A", turn="turn:A-1", refs=("mem:a@1",))
    b_root = _store_root_with_audit(
        tmp_path, "store-b", session="session:B", turn="turn:B-1", refs=("mem:b@1",))
    a_widget = _widget(_page(_Store(a_root, entries=[_entry("mem:a")]), store_root=a_root,
                             turn_source=_Source("session:A", "turn:A-1")))
    b_widget = _widget(_page(_Store(b_root, entries=[_entry("mem:b")]), store_root=b_root,
                             turn_source=_Source("session:B", "turn:B-1")))

    assert [ref.raw for ref in a_widget.page.injected().refs] == ["mem:a@1"]
    assert [ref.raw for ref in b_widget.page.injected().refs] == ["mem:b@1"]
    assert a_widget.page.store_root() == a_root
    assert b_widget.page.store_root() == b_root


def test_a_page_whose_store_lacks_that_turn_says_no_record(tmp_path):
    a_root = _store_root_with_audit(
        tmp_path, "store-a2", session="session:A", turn="turn:A-1")
    page = _page(_Store(a_root, entries=[_entry("mem:a")]), store_root=a_root,
                 turn_source=_Source("session:B", "turn:B-1"))   # 故意错配
    page.load()

    injected = page.injected()
    assert injected.state == "absent", injected.describe()
    assert "暂无记录" in injected.describe()
    assert "不等于本轮" in injected.describe()


# ---------------------------------------------------------------------------
# 终态：只结束自己那一轮；一次可见通知；零查询
# ---------------------------------------------------------------------------


class _TerminalView:
    """终态视图的最小面：`view.projection.terminal_payload["turnId"]` 是真值来源。"""

    def __init__(self, turn_id):
        self.projection = types.SimpleNamespace(
            terminal_payload={"turnId": str(turn_id)} if turn_id else None)


def _bare_lane():
    from pet.assistant import harness_lane as lane_mod

    panel = types.SimpleNamespace(
        config=types.SimpleNamespace(dir=""),
        session=types.SimpleNamespace(character_id="assistant"))
    return lane_mod, lane_mod.HarnessLane(panel)


def test_the_terminal_key_reads_the_turn_that_owns_it():
    lane_mod, _lane = _bare_lane()
    assert lane_mod.memory_terminal_key(_TerminalView("turn:A-1")) == "turn:A-1"
    assert lane_mod.memory_terminal_key(_TerminalView("")) == "", "认不出就该返回空（不猜）"
    assert lane_mod.memory_terminal_key(types.SimpleNamespace()) == ""


def test_a_stale_terminal_does_not_finish_the_newer_turn():
    lane_mod, lane = _bare_lane()
    lane._memory_turn = page_mod.TurnContext.of("session:1", "turn:B-2")   # 新提交在跑
    lane._note_memory_terminal(_TerminalView("turn:A-1"))                  # 旧终态迟到

    current = lane.turn_context()
    assert current.turn_id == "turn:B-2", current
    assert current.finished is False, "旧终态把新一轮标成已结束（缓存会被误作废）"

    lane._note_memory_terminal(_TerminalView("turn:B-2"))
    assert lane.turn_context().finished is True, "本轮自己的终态没有生效"


def test_the_terminal_seam_and_the_notification_read_no_store(monkeypatch):
    lane_mod, lane = _bare_lane()
    lane._memory_turn = page_mod.TurnContext.of("session:1", "turn:B-2")
    reads = _counting_reads(monkeypatch)

    lane._note_memory_terminal(_TerminalView("turn:B-2"))
    lane._refresh_memory_page()          # 没有宿主 → 什么都不做
    assert reads == [], f"终态/通知顺手查了库：{reads}"
    assert lane.turn_context().finished is True


def test_the_terminal_notification_reaches_only_its_own_page(tmp_path, monkeypatch):
    """一次通知走"面板 → 页内宿主 → 六页 → 记忆页壳"这条已有对象链，不广播。"""
    lane_mod, lane = _bare_lane()
    calls: list = []
    lane.panel.settings_host = types.SimpleNamespace(
        _ai_window=types.SimpleNamespace(
            memory_widget=types.SimpleNamespace(
                refresh_if_visible=lambda: calls.append("own"))))
    other_lane = lane_mod.HarnessLane(types.SimpleNamespace(
        config=types.SimpleNamespace(dir=""),
        session=types.SimpleNamespace(character_id="assistant"),
        settings_host=types.SimpleNamespace(
            _ai_window=types.SimpleNamespace(memory_widget=types.SimpleNamespace(
                refresh_if_visible=lambda: calls.append("other"))))))

    lane._refresh_memory_page()
    other_lane._refresh_memory_page()
    assert calls == ["own", "other"], calls

    # 页面关着：即使终态使缓存失效，通知也不重画、不查库。
    lane._memory_turn = page_mod.TurnContext.of("session:1", "turn:1-1")
    root = str(tmp_path / "audit")
    widget = _widget(_page(_Store(root, entries=[_entry()]), store_root=root,
                           turn_source=lane))
    try:
        lane.panel.settings_host = types.SimpleNamespace(
            _ai_window=types.SimpleNamespace(memory_widget=widget))
        widget.search.setText("搜不到任何行")
        assert widget.rows_list.count() == 0
        reads = _counting_reads(monkeypatch)
        lane._note_memory_terminal(_TerminalView("turn:1-1"))
        lane._refresh_memory_page()
        assert reads == [], f"关着的页面被重画了：{reads}"

        # 搜索遮住所有行也不能让终态审计消失；终态前后用真实 SQLite 读数区分。
        widget.widget.show()
        lane._memory_finished = ("", "")
        widget.refresh()
        reads.clear()
        _store_root_with_audit(tmp_path, "audit", session="session:1", turn="turn:1-1",
                               refs=("mem:1@1", "mem:9@3"))
        lane._note_memory_terminal(_TerminalView("turn:1-1"))
        lane._refresh_memory_page()
        _widget_wait_idle(widget)
        assert reads == [(root,)], "页面开着，终态通知应当只让本页重读一次"
        assert widget.turn_audit.isVisible()
        assert widget.turn_audit.text().startswith("本轮注入了 2 条记忆")
        assert "mem:9@3" in widget.turn_audit.toolTip()
        assert "mem:1@1" not in widget.turn_audit.toolTip()
        assert calls == ["own", "other"], calls
    finally:
        widget.widget.deleteLater()


def test_a_finished_flag_invalidates_only_this_pages_cache(tmp_path, monkeypatch):
    """终态落在页面上只有一种形态：**本页**下一次读时重读一次，不推、不改身份。"""
    root = _store_root_with_audit(
        tmp_path, "fin", session="session:A", turn="turn:A-1", refs=("mem:a@1",))
    source = _Source("session:A", "turn:A-1")
    page = _page(_Store(root, entries=[_entry("mem:a")]), store_root=root,
                 turn_source=source)
    reads = _counting_reads(monkeypatch)

    page.load()
    page.injected()
    after_first = len(reads)
    assert after_first == 1, f"开页应当只读一次：{reads}"

    page.injected()
    assert len(reads) == after_first, "上下文没变却又读了一次（缓存没生效）"

    source.finished = True
    assert page.turn_context().finished is True
    page.injected()
    assert len(reads) == after_first + 1, "finished 变了却没失效（页面停在旧快照上）"
    assert page.turn_context().turn_id == "turn:A-1", "终态不该换掉身份"


# ---------------------------------------------------------------------------
# 生产装配：HarnessConfigLink 包住真客户端的实例事实要能透传
# ---------------------------------------------------------------------------


def test_the_real_config_link_forwards_the_verified_store_root(tmp_path):
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.memory_turn_refs import store_root_of
    from pet.harness_client.instance_facts import InstanceFacts

    root = _store_root_with_audit(
        tmp_path, "wrapped", session="session:W", turn="turn:W-1")
    client = _Store(root)
    client.instance_facts = InstanceFacts(
        profile_id="profile:one", store_root=root, workspace_root="",
        workspace_id="ws:one", backend_id="backend:one", connection_id=None,
        server_pid=42, server_started_at="2026-11-18T10:00:00.000Z")

    assert store_root_of(HarnessConfigLink(lambda: client)) == root, (
        "不 unwrap client() 就永远读不到 hello 报的 storeRoot")


def test_a_dead_config_link_degrades_to_no_root_instead_of_guessing():
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.memory_turn_refs import store_root_of

    def boom():
        raise RuntimeError("这一侧没有连接")

    assert store_root_of(HarnessConfigLink(boom)) == ""


def test_extra_pages_hands_the_lane_to_the_memory_page(tmp_path):
    from pet.assistant import ai_settings_entry
    from pet.config import Config

    source = _Source("session:H", "turn:H-1")
    root = _store_root_with_audit(
        tmp_path, "assembled", session="session:H", turn="turn:H-1", refs=("mem:1@1",))
    store = _Store(root, entries=[_entry()])
    store.instance_facts = types.SimpleNamespace(store_root=root)
    pages = ai_settings_entry.extra_pages(
        Config(base=tmp_path), connection=store, turn_source=source, include_goal=False)
    assert [title for title, _ in pages] == ["记忆", "能力与工具"]
    memory = dict(pages)[ai_settings_entry.MEMORY_TITLE]
    _widget_wait_idle(memory)
    resolved = memory.page.turn_context()
    assert (resolved.session_id, resolved.turn_id) == ("session:H", "turn:H-1"), resolved
    # B5：那一句"本轮用过（第 N 版）"从表格的观察时间格里挪进**行的悬停说明**
    # （次行只留 作用域·来源·时间，第三档信息进 tooltip，不挤 720 的列）。
    row = memory.rows_list.row_widget(0)
    assert "本轮用过（第 1 版）" in row.toolTip(), row.toolTip()


def test_turn_source_is_lazy_so_a_late_lane_still_counts(monkeypatch):
    """面板的 `_harness_lane` 是懒建槽：装配那一刻还没建，之后建好也要能拉到。"""
    from pet.assistant import ai_settings_entry

    panel = types.SimpleNamespace(_config_link=lambda: None, _harness_lane=None)
    owner = types.SimpleNamespace()
    monkeypatch.setattr(ai_settings_entry, "host_of", lambda widget: panel)
    source = ai_settings_entry.turn_source_for(owner)
    assert callable(source), "turn_source 必须惰性（装配时 lane 可能还不存在）"
    page = _page(_Store(""), turn_source=source)
    assert page.turn_context() == page_mod.TurnContext(), "还没有 lane 时必须是空上下文"

    lane_mod, lane = _bare_lane()
    lane._memory_turn = page_mod.TurnContext.of("session:L", "turn:L-1")
    panel._harness_lane = lane
    resolved = page.turn_context()
    assert (resolved.session_id, resolved.turn_id) == ("session:L", "turn:L-1"), resolved


# ---------------------------------------------------------------------------
# 零活页面：一次 SQL 都不发
# ---------------------------------------------------------------------------


def test_without_a_memory_page_no_audit_read_happens(monkeypatch):
    reads = _counting_reads(monkeypatch)
    lane_mod, lane = _bare_lane()
    lane._memory_turn = page_mod.TurnContext.of("session:1", "turn:1-1")
    assert lane.turn_context().turn_id == "turn:1-1"
    lane._refresh_memory_page()
    assert reads == [], f"没有页面却读了审计：{reads}"


# ---------------------------------------------------------------------------
# 陈旧用户文案（M1 已有登记表）
# ---------------------------------------------------------------------------


def test_the_stale_no_workspace_registry_sentence_is_gone():
    from pathlib import Path

    import pet.assistant.memory_authoring as authoring

    for name, module in (("memory_page.py", page_mod),
                         ("memory_authoring.py", authoring)):
        text = Path(module.__file__).read_text(encoding="utf-8")
        assert "没有工作区登记表" not in text, f"{name} 仍说产品没有工作区登记表"
        assert "W14 X3" not in text, f"{name} 仍把 W14 X3 当今天的口径"
