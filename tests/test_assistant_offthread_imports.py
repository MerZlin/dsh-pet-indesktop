# -*- coding: utf-8 -*-
"""四条后台路径上的 import 位置：**import 只许在 GUI 线程发生**。

这一族崩溃的机理记在 `pet/assistant/heavy_imports.py` 的模块 docstring 里：后台线程
import 一个还没载入的模块，解释器要 `marshal.loads` 一个 `.pyc`，与进程里另一根线程
的 GC 撞车，报 `0xC0000005`；**import 锁修不了**（崩的时候那条线程已经持锁）。修法
是 2026-12-11 定下的那条：import 在 GUI 线程做完，worker 只拿已经建好的对象 /
只读 `sys.modules` 缓存。

本文件给同族剩下的四处各一条判据。每处的判据是两个机器事实：

1. **worker 起步的缓存快照里已经有它要的模块**（`Thread.start` 那一刻的
   `sys.modules`）——这就是「worker 只读缓存」；
2. **worker 里没有发生真正的模块载入**（`importlib._bootstrap._find_and_load` 在非
   主线程上零调用）。`import` 一个已缓存的模块不会走到那里；走到那里就是要编译
   字节码，也就是崩点。

「功能仍可用」逐处单独断言（不是"调用没抛异常"）。同步只用 `join` / Qt 排队信号 /
`processEvents`，没有 `sleep` 猜时序。
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QScrollArea, QVBoxLayout, QWidget  # noqa: E402

from pet.assistant import background_view as background_mod  # noqa: E402
from pet.assistant import harness_history_ui  # noqa: E402
from pet.assistant import harness_sessions  # noqa: E402
from pet.harness_client.projection import durable_from_envelope  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 探针
class _ImportWatch:
    """记录「非主线程里的真正 import」与「每条线程起步时的 `sys.modules` 快照」。

    `_find_and_load` 只在模块**不在** `sys.modules`、真的要载入（读 `.pyc` /
    `marshal.loads`）时才被调用，所以它就是这一族崩溃的判据本身：缓存命中不会经过它。
    """

    def __init__(self) -> None:
        self.misses: list[tuple[str, str]] = []
        self.starts: list[tuple[str, frozenset, threading.Thread]] = []
        self._find = None
        self._start = None

    def __enter__(self) -> "_ImportWatch":
        import importlib

        self._find = importlib._bootstrap._find_and_load
        self._start = threading.Thread.start
        original_find = self._find
        original_start = self._start

        def find(name, import_):
            if threading.current_thread() is not threading.main_thread():
                self.misses.append((threading.current_thread().name, name))
            return original_find(name, import_)

        def start(thread):
            self.starts.append((thread.name, frozenset(sys.modules), thread))
            return original_start(thread)

        importlib._bootstrap._find_and_load = find
        threading.Thread.start = start
        return self

    def __exit__(self, *_exc) -> None:
        import importlib

        importlib._bootstrap._find_and_load = self._find
        threading.Thread.start = self._start

    def thread(self, name: str) -> threading.Thread | None:
        return next((thread for started, _, thread in self.starts if started == name), None)

    def cached_at_start(self, name: str) -> frozenset:
        row = next((cached for started, cached, _ in self.starts if started == name), None)
        assert row is not None, f"没有名为 {name!r} 的线程被起过：{[n for n, _, _ in self.starts]}"
        return row


@contextlib.contextmanager
def _forgotten(*names: str):
    """把模块临时从 `sys.modules` 摘掉，让"worker 里第一次 import"必须是真载入。

    不摘的话，判据可能因为"别的用例已经把它载入了"而空转（绿得没有意义）。收尾把
    原对象原样放回，后面的用例看到的仍是它们自己 import 的那一个。

    **父包上的同名属性也要摘**：`from . import harness_search` 走的是
    `importlib._bootstrap._handle_fromlist`，它先在父包上 `hasattr`——属性还在就直接返回
    那个旧对象，**不**去 `sys.modules` 里补回条目。只摘 `sys.modules` 的话，判据在"前面
    有别的用例载入过它"的全量顺序里就永远看不见那次载入（`cached_at_start` 少了它），
    而单跑（此前没人 import 过）却是绿的——同一个用例两种结论。摘掉属性才是"这一次必须
    真载入"，也才让 `_ImportWatch` 抓得住"载入落在哪根线程"。
    """
    saved: dict[str, object] = {}
    parents: dict[str, tuple[object, object]] = {}
    for name in names:
        module = sys.modules.pop(name, None)
        if module is None:
            continue
        saved[name] = module
        parent_name, _, attribute = name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is not None and getattr(parent, attribute, None) is module:
            parents[name] = (parent, attribute)
            delattr(parent, attribute)
    try:
        yield
    finally:
        for name in names:
            sys.modules.pop(name, None)
        for name, (parent, attribute) in parents.items():
            setattr(parent, attribute, saved[name])
        sys.modules.update(saved)


def _deliver_queued() -> None:
    """把排队信号送到 GUI 线程（worker 已经 join 过，这里不该还有新的投递）。

    只 `processEvents()`：排队连接送来的是 `QMetaCallEvent`，这一拍就会派发到接收方。
    不要用无接收者的 `sendPostedEvents()`——那个把整个进程的排队事件（含别人排下的
    `DeferredDelete`）一起引爆在当前用例上（`tests/conftest.py::_close_qt_top_level_widgets`
    已否决，见 `tests/test_assistant_pump_scope_guard.py`）。
    """
    app.processEvents()


# ---------------------------------------------------------------- 1. 会话检索预热
def test_the_session_search_warm_builds_the_searcher_on_the_gui_thread(tmp_path):
    """`SessionSearchController.warm()`：检索器（= 内核 + harness 检索源的 import）在 GUI 线程建。

    改前：`warm()` 起一条 `assistant-search-warm`，`searcher_provider()` 在**那条线程**上
    被第一次调用 → `from . import harness_search` 在后台线程载入模块。改后：provider 在
    `warm()` 里（GUI 线程）调用，worker 只拿到建好的 searcher、只调 `warm()`。
    """
    from tests.test_assistant_search_wiring import _panel

    panel, _service, _cfg = _panel(tmp_path)
    try:
        calls: list[str] = []

        from pet.assistant import session_search as kernel

        def fake_warm(self, **_kwargs):
            calls.append(threading.current_thread().name)
            return 0

        original = kernel.SessionSearcher.warm
        kernel.SessionSearcher.warm = fake_warm
        try:
            with _forgotten("pet.assistant.harness_search"), _ImportWatch() as watch:
                controller = panel._ensure_search_controller()
                thread = watch.thread("assistant-search-warm")
                assert thread is not None, "预热没有起线程（这条用例盯的就是那条 worker）"
                thread.join(120)
        finally:
            kernel.SessionSearcher.warm = original
    finally:
        panel.deleteLater()
        app.processEvents()

    assert watch.misses == [], (
        "预热的 worker 里发生了真正的模块载入（这就是 0xC0000005 那条崩溃源）：%r"
        % (watch.misses,))
    assert "pet.assistant.harness_search" in watch.cached_at_start("assistant-search-warm"), (
        "worker 起步时 harness 检索源还没在缓存里——它会在 worker 里被载入：%r"
        % (sorted(watch.cached_at_start("assistant-search-warm"))[:0],))
    assert calls == ["assistant-search-warm"], (
        "检索器的预热没跑在 worker 上（说明 worker 与 provider 的边界变了）：%r" % (calls,))
    assert controller.warm() is False, "预热只做一次（`_warmed` 已钉住）"
    assert panel._session_searcher_for_use() is panel._session_searcher, (
        "检索器不是同一个实例：GUI 线程建的那一个没被复用，第一次查询会重建（再付一遍冷态）")


# ---------------------------------------------------------------- 2. 后台服务 RPC
def test_the_background_action_worker_finds_the_rpc_module_already_cached():
    """`background_view.run_action`：RPC 调用面在调用线程（GUI）预取，worker 只读缓存。

    这条 worker 是通用闸门（`callable_` 由调用方给）。改前若 callable 的第一次调用才
    import 客户端模块（这条链上唯一的 import），那次载入就落在后台线程上。
    """
    from tests.test_assistant_background_view import _FakeClient

    client = _FakeClient(services=())
    bridge = background_mod.BackgroundBridge()
    seen: list[tuple] = []
    bridge.refreshed.connect(lambda result, error: seen.append((result, error)))
    try:
        with _forgotten("pet.harness_client.client"), _ImportWatch() as watch:
            bridge.request_refresh(lambda: client.background_list(object()))
            thread = watch.thread("assistant-background-action")
            assert thread is not None, "没有起后台动作线程（这条用例要盯的就是它）"
            thread.join(60)
            _deliver_queued()
    finally:
        bridge.deleteLater()
        app.processEvents()

    assert watch.misses == [], (
        "后台动作 worker 里发生了真正的模块载入：%r" % (watch.misses,))
    assert "pet.harness_client.client" in watch.cached_at_start("assistant-background-action"), (
        "worker 起步时 RPC 客户端模块还没进缓存——callable 的第一次调用会在 worker 里载入它")
    assert client.list_calls == 1, "后台列表读没有真的发出去（功能被改坏了）"
    assert seen, "读回的结局没有回到 GUI 线程"
    result, error = seen[0]
    assert error == "" and result is not None, "读回失败：%r / %r" % (result, error)
    assert tuple(result.processes) == (), "空列表被读成了别的东西：%r" % (result.processes,)


# ---------------------------------------------------------------- 3/4. Harness 历史
class _Identity(types.SimpleNamespace):
    pass


_IDENTITY = _Identity(session_id="session:x", branch_id="branch:main",
                      profile_id="profile:local", backend_id="backend:local-harness")


class _Canonical:
    history_revision = (0, -1)
    high_watermark = 0

    def recent_events(self, _limit):
        return ()


class _OfflineTurn:
    """离线历史：`client` 为空，读回的就是投影握着的那一页（`open_transcript` 的离线分支）。"""

    client = None
    identity = _IDENTITY

    def canonical(self):
        return _Canonical()

    def view(self):
        return None


class _OfflineAssistant:
    root = ""
    config = {}

    def attach_turn(self, _session_id, **_kwargs):
        return _OfflineTurn()


class _GoalHistory:
    def wire_scope(self, identity):
        return identity

    def load(self, _scope):
        self.loaded = True

    def restore(self, _widgets, **_kwargs):
        self.restored = True


class _Lane:
    _closed = False
    turn = None
    history = ()

    def __init__(self, panel, assistant=None):
        self.panel = panel
        self._assistant = assistant
        self.accepted: list = []

    def retire_history_ui(self, _projection):
        pass

    def accept_history_page(self, page, message_id=""):
        self.accepted.append((page, message_id))


class _Projection:
    history_revision = (0, -1)


class _FreshClient:
    """只实现读回那几处用到的方法；`failure` 为空 = 连接正常。"""

    failure = None

    def __init__(self, events=()):
        self._events = tuple(events)
        self.fetched: list = []

    def projection(self, _identity):
        return _Projection()

    def fetch_range(self, _identity, first, last, **_kwargs):
        self.fetched.append((first, last))
        return tuple(event for event in self._events if first <= event.sequence <= last)


class _PanelStub(QWidget):
    """`HistoryPager` 的宿主：必须是 QObject（pager 以它为 parent），其余只给读回用到的面。"""

    def __init__(self):
        super().__init__()
        self.conversation_body = QWidget(self)
        self.conversation_layout = QVBoxLayout(self.conversation_body)
        self.conversation = QScrollArea(self)
        self.goal_action_history = _GoalHistory()
        self.goal_conversation_card = object()
        self.states: list = []

    def _clear_bubbles(self):
        pass

    def _set_state(self, text, **_kwargs):
        self.states.append(text)

    def _sync_empty_state(self):
        pass

    def _reveal_message(self, _message_id):
        pass


def _pager(lane):
    panel = _PanelStub()
    lane.panel = panel
    return harness_history_ui.HistoryPager(lane)


def test_the_history_refresh_worker_finds_the_read_path_modules_already_cached():
    """`HistoryPager.reread`：读回路径的延迟 import 在 GUI 线程预取，worker 只读缓存。

    读回这条链在 `harness_sessions` 里是**函数级** import（提到模块顶层会与
    `harness_search` 成环）：`goal_continue` / `harness_projection` 由
    `_transcript_turns` 取，`harness_search` 由锚点窗口取。改前第一次读回就把它们
    载入在 `assistant-history-refresh` 线程上。
    """
    from pet.assistant import harness_history_ui as history_mod

    lane = _Lane(None, _OfflineAssistant())
    pager = _pager(lane)
    try:
        client = _FreshClient()
        with _forgotten("pet.assistant.goal_continue"), _ImportWatch() as watch:
            pager.reread(client, _IDENTITY)
            thread = watch.thread("assistant-history-refresh")
            assert thread is not None, "历史重读没有起线程（这条用例要盯的就是它）"
            thread.join(120)
            _deliver_queued()
    finally:
        pager.deleteLater()
        app.processEvents()

    assert watch.misses == [], (
        "历史重读 worker 里发生了真正的模块载入：%r" % (watch.misses,))
    assert "pet.assistant.goal_continue" in watch.cached_at_start("assistant-history-refresh"), (
        "worker 起步时读回路径的延迟 import 还没进缓存——它会在 worker 里被载入")
    assert len(lane.accepted) == 1, "读回的页没有落到 GUI 侧（功能被改坏了）：%r" % (lane.accepted,)
    page, _message_id = lane.accepted[0]
    assert page is not None and hasattr(page, "turns"), "读回的不是一页历史：%r" % (page,)
    assert pager._refresh is None, "读回的令牌没有收口（GUI 侧还在等）：%r" % (pager._refresh,)


def test_the_history_page_worker_finds_the_read_path_modules_already_cached():
    """`HistoryPager._load`：「载入更早的消息」的 worker 同样只读缓存。

    这条比 `reread` 多一步：`older_transcript` 会 fold 出 `TranscriptTurn`，所以
    `_transcript_turns` 一定会被走到（`goal_continue` / `harness_projection` 的
    import 就在那里）。结果是纯粹的事件拼接，不碰控件。
    """
    lane = _Lane(None, _OfflineAssistant())
    pager = _pager(lane)
    try:
        events = tuple(
            durable_from_envelope({
                "category": "model_message",
                "payload": {"blocks": [{"kind": "text", "text": f"旧消息 {sequence}"}]},
                "sequence": sequence,
                "eventId": f"session:x/branch:main/{sequence}",
                "recordedAt": "2026-12-01T00:00:00Z",
                "identity": {"profileId": "profile:local", "backendId": "backend:local-harness",
                             "sessionId": "session:x", "branchId": "branch:main",
                             "turnId": f"turn:{sequence}"},
            })
            for sequence in range(1, 5))
        client = _FreshClient(events)
        pager.client, pager.identity = client, _IDENTITY
        pager.events = (types.SimpleNamespace(sequence=5,
                                              identity=types.SimpleNamespace(turn_id="")),)
        pager.button.setEnabled(True)
        loaded: list[tuple] = []
        pager._loaded.disconnect(pager._apply)          # 这一条只钉 worker 与它的载荷
        pager._loaded.connect(lambda *payload: loaded.append(payload))
        with _forgotten("pet.assistant.goal_continue"), _ImportWatch() as watch:
            pager._load()
            thread = watch.thread("assistant-history-page")
            assert thread is not None, "翻页没有起线程（这条用例要盯的就是它）"
            thread.join(120)
            _deliver_queued()
    finally:
        pager.deleteLater()
        app.processEvents()

    assert watch.misses == [], (
        "翻页 worker 里发生了真正的模块载入：%r" % (watch.misses,))
    assert "pet.assistant.goal_continue" in watch.cached_at_start("assistant-history-page"), (
        "worker 起步时读回路径的延迟 import 还没进缓存——它会在 worker 里被载入")
    assert client.fetched == [(1, 4)], "翻页没有按可见窗口去取：%r" % (client.fetched,)
    assert loaded, "worker 的载荷没有回到 GUI 线程（功能被改坏了）"
    _generation, got_events, got_turns, error = loaded[0]
    assert error == "", "翻页报错了：%r" % (error,)
    assert [event.sequence for event in got_events] == [1, 2, 3, 4], (
        "翻页读回的事件不对：%r" % ([event.sequence for event in got_events],))
    assert [turn.turn_id for turn in got_turns] == ["turn:1", "turn:2", "turn:3", "turn:4"], (
        "翻页没有 fold 出回合（说明 `_transcript_turns` 没被走到）：%r"
        % ([turn.turn_id for turn in got_turns],))


def test_the_read_path_prefetch_covers_every_lazy_import_in_that_path():
    """预取清单不许漏：`harness_sessions` 里读回路径上的**函数级** import 都要在里面。

    为什么要有这条：清单是手写的，函数级 import 是分散的。漏一个，那一个就在 worker 里
    第一次载入，而上面四条判据会各自"恰好"绿（只盯自己那一个模块）。这条按 AST 把
    `harness_sessions` 的函数级相对 import 全部枚举出来，与
    `prefetch_read_path()` 的清单对账；不在清单里的必须显式列在 `_NOT_READ_PATH`。
    """
    import ast
    from pathlib import Path

    source = Path(harness_sessions.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    lazy: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.ImportFrom) and child.level:
                if child.module:
                    lazied = child.module.split(".")[0]
                else:                       # `from . import harness_digest` 这种形状
                    lazied = child.names[0].name.split(".")[0]
                prefix = "pet.assistant." if child.level == 1 else "pet."
                lazy.add(prefix + lazied)
    #: 不在这条读回路径上的函数级 import：各自有别的归属（发现 / 重试 / 退出收口）。
    _NOT_READ_PATH = {
        "pet.assistant.harness_session",   # `discover` 的"引擎不可用"原因
        "pet.assistant.harness_digest",    # `prepare_history_retry`（重试路径）
    }
    missing = sorted(set(harness_sessions.READ_PATH_MODULES) - lazy)
    assert not missing, "预取清单里有读回路径根本不 import 的模块：%r" % (missing,)
    uncovered = sorted(lazy - set(harness_sessions.READ_PATH_MODULES) - _NOT_READ_PATH)
    assert not uncovered, (
        "读回路径上还有函数级 import 没进 `READ_PATH_MODULES`（它会在 worker 里第一次载入）：%r"
        % (uncovered,))
