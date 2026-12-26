# -*- coding: utf-8 -*-
"""记忆页够不到更早的记录（2026-11-17 走查）：搜索 / 加载更多 / 重新打开时重读。

现场：每个作用域 `limit=100`（`memory_page.py` 的 `DEFAULT_LIMIT`），有更早数据时页面
只说一句「另有 N 条更早的没有显示」——没有搜索、没有翻页/加载更多，控件只有回收站筛选
与表格；而且窗口已经开着时再点一次入口只 `show()/raise()`，记忆页**不重读**，别处刚记下
的事实要等重启才看得见。

三条判据：

1. **搜索只在已加载的这批里搜，并且明说这件事。** `memory.query` 的 `text` 参数在产品侧
   没有可验证的语义（Rust 侧不在这棵树里），拿它冒充"全库搜"就是一句假话；所以搜索是
   本地按正文过滤，页面上写明"这批已加载的 N 条里命中 M 条，不是全库搜索"。
2. **「加载更多」跟着服务端自己的游标追加，不重查第一页。** `memory.query` 的答复里有
   `nextCursor`（`crates/pet-store/src/memory.rs::query_page` 的 keyset 位置，答复里
   `nextCursor` 存在当且仅当 `truncated > 0`），请求参数 `cursor` 继续同一份答复。
   一页同时读 user / workspace 两段（`persona`/`session` 天生不进总表，见判据层文档），
   所以**每段各自持有自己的游标**——游标绑定的是铸造它的那套筛选集合，拿 A 段的游标去问
   B 段会被服务端如实拒绝。老服务端不返回 `nextCursor` 时按"没有更多"处理：不许崩，也不
   许发一个没有位置的查询。
3. **重新打开会重读。** 窗口已经开着时再点入口，记忆页要重新 `memory.query`。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

_APP: list = []


def _qapp():
    from PySide6.QtWidgets import QApplication

    if _APP:
        return _APP[0]
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _APP.append(app)
    return app


def _module():
    from pet.assistant import memory_page

    return memory_page


def _entry(entry_id: str, text: str, *, scope: str = "user", **overrides) -> dict:
    entry = {
        "id": entry_id,
        "scope": scope,
        "scopeId": "user:profile" if scope == "user" else "ws:one",
        "kind": "fact",
        "text": text,
        "status": "active",
        "review": "fresh",
        "revision": 1,
        "origin": "explicit_user",
        "pinned": False,
        "sourceRefs": [{"engine": "harness", "sessionId": "s1"}],
        "observedAt": "2026-11-16T08:00:00.000Z",
    }
    entry.update(overrides)
    return entry


class _FakeMemoryStore:
    """假服务端：按 `pet-store` 的**游标**语义切页（那是真后端的行为，不是常数）。

    三个要点都在 `crates/pet-store/src/memory.rs::query_page` 与
    `MemoryCursor::decode` 里，替身必须照抄，否则「加载更多」测出来的是替身的形状：

    * 一页从 `cursor` 指的位置**往后**切，`truncated` 报的是**这一页之后还剩多少条**；
    * `nextCursor` 存在当且仅当 `truncated > 0`；
    * 游标绑定铸造它的筛选集合：拿 user 那段的游标去问 workspace 会当场失败（真服务端回
      `-32602` `filter_mismatch`）。这条在替身里是断言，不是宽容。
    """

    def __init__(self, entries=None, *, next_cursor: bool = True):
        self.entries: list[dict] = [dict(entry) for entry in (entries or [])]
        self.calls: list[tuple[str, dict]] = []
        #: False = 模拟一个不支持游标的老服务端（答复里根本没有 `nextCursor` 这个键）。
        self.next_cursor = next_cursor
        #: True = 带游标的查询直接炸（模拟"再读一批"这一步传输断了）。
        self.fail_cursor = False

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceRoot": "D:/fake/ws",
                    "workspaceId": "ws:one", "interpreterGrant": "workspace"}
        if method == "memory.query":
            if payload.get("cursor") and self.fail_cursor:
                raise ConnectionError("transport closed")
            return self._query(payload)
        if method == "config.schema":
            return {"schemaVersion": "pet-config-v1",
                    "protocols": ["openai_chat"], "namespaces": []}
        if method == "config.get":
            return {"kind": "config.get", "namespace": params.get("namespace"),
                    "present": False, "revision": 0,
                    "document": {"workspace": {"workspaceId": "ws:one",
                                               "canonicalPath": "D:/fake/ws"}}}
        raise AssertionError(f"记忆页不该发 {method}")

    def _query(self, params) -> dict:
        scope = params.get("scope")
        limit = max(1, int(params.get("limit") or 0))
        rows = [dict(entry) for entry in self.entries if entry["scope"] == scope]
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
        assert str(cursor).startswith(prefix), (
            f"游标被借给了另一套筛选集合：{cursor!r} 拿去问 scope={scope!r}")
        return int(str(cursor)[len(prefix):])


def _queries(store) -> list[dict]:
    return [params for method, params in store.calls if method == "memory.query"]


def _wait(widget, budget: float = 5.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _widget(store, *, limit=None):
    _qapp()
    module = _module()
    page = module.MemoryPage(store) if limit is None else module.MemoryPage(store, limit=limit)
    widget = module.MemoryWidget(page)
    _wait(widget)
    return widget


def _column_texts(widget, column: int = 0) -> list[str]:
    """主行正文（B5：行结构取代表格；`column` 只为不改调用点，只认同一个下标）。"""
    assert column == 0, "行结构只有主行/次行两块，没有第三列"
    return widget.rows_list.texts()


# ---------------------------------------------------------------------------
# 1. 搜索：只在已加载的这批里搜，并且把范围写在页面上
# ---------------------------------------------------------------------------


def test_search_filters_the_rows_already_loaded_and_says_where_it_looked():
    store = _FakeMemoryStore([
        _entry("mem:1", "这个仓库用 pytest -q 就够"),
        _entry("mem:2", "报告先给结论，再给过程"),
        _entry("mem:3", "pytest 的缓存目录是 .pytest_cache"),
    ])
    widget = _widget(store)
    assert widget.rows_list.count() == 3
    queries_before = len(_queries(store))

    widget.search.setText("pytest")

    # 本地筛：不发第二次查询（不拿语义未验证的服务端关键词冒充全库搜）
    assert len(_queries(store)) == queries_before, _queries(store)
    texts = _column_texts(widget)
    assert len(texts) == 2, texts
    assert all("pytest" in text for text in texts), texts

    summary = widget.page.describe()
    assert "pytest" in summary, summary
    assert "已加载" in summary, f"没有说清搜索范围：{summary}"
    assert "不是全库搜索" in summary, f"没有否认全库搜索：{summary}"
    assert "3 条" in summary and "2 条" in summary, summary

    # 清空搜索框 → 三行全回来（筛的不是"被删掉的行"）
    widget.search.setText("")
    assert widget.rows_list.count() == 3


def test_search_says_that_older_rows_were_not_searched():
    """还有更早的没加载时：明说它们**不在**这批里，别让用户以为搜过了。"""
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条 pytest") for index in range(150)])
    widget = _widget(store, limit=100)
    assert widget.rows_list.count() == 100

    widget.search.setText("pytest")

    summary = widget.page.describe()
    assert "50" in summary, summary
    assert "加载更多" in summary, f"没有把用户指到能救的那一步：{summary}"


# ---------------------------------------------------------------------------
# 2. 加载更多：跟着服务端游标**追加**，不把第一页再发一遍
# ---------------------------------------------------------------------------


def test_load_more_follows_the_cursor_and_does_not_re_read_the_first_page():
    """第二页的判据是"带着服务端给的位置往后切"，不是"把窗口涨大一档再整批重查"。

    涨窗口那一版有两个用户看得见的后果：第一页的请求被**再发一遍**（同一个筛选集合在
    同一次翻页里问两次），以及页面在"整批重查"与"追加"之间摇摆——一旦服务端的排序在
    两次查询之间动过，同一行就能出现两次。这里两条都钉住。
    """
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条") for index in range(150)])
    widget = _widget(store, limit=100)
    assert widget.rows_list.count() == 100
    first = _queries(store)
    assert [params.get("cursor") for params in first] == [None, None], (
        f"开头两段都该从头上开始：{first}")

    widget.more.click()
    _wait(widget)

    walked = _queries(store)
    # 只有 user 那一段还有剩下的：第二次**只**多读这一页，不重发前面读过的段
    assert len(walked) == len(first) + 1, f"翻一次却发了这么多查询：{walked}"
    assert walked[-1].get("cursor") == "cur:user:100", (
        f"第二页没有带服务端给的位置：{walked[-1]}")
    assert widget.rows_list.count() == 150, "第二页没到"
    ids = [row.id for row in widget.page.rows()]
    assert len(ids) == len(set(ids)), f"同一行出现了两次：{ids}"

    summary = widget.page.describe()
    assert "另有" not in summary, summary
    assert widget.more.isHidden(), "没有更早的了还留着「加载更多」就是一句假话"


def test_each_scope_pages_with_its_own_cursor():
    """一页同时读 user / workspace 两段，游标必须**各段各的**。

    服务端的游标绑定铸造它的那套筛选集合；把 user 那段的游标拿去问 workspace 会被如实
    拒绝（`-32602` `filter_mismatch`）。所以"一段一个前进位置"不是实现细节，是契约。
    """
    store = _FakeMemoryStore(
        [_entry(f"u:{index}", f"跨项目第 {index} 条") for index in range(150)]
        + [_entry(f"w:{index}", f"工作区第 {index} 条", scope="workspace")
           for index in range(120)])
    widget = _widget(store, limit=100)
    assert widget.rows_list.count() == 200, "开头两段各读一页"

    widget.more.click()
    _wait(widget)

    walked = _queries(store)[2:]
    assert [params.get("cursor") for params in walked] == [
        "cur:user:100", "cur:workspace:100"], walked
    assert widget.rows_list.count() == 270, "两段都该把剩下的读回来"
    assert widget.more.isHidden(), "两段都读完了，按钮还在"


def test_load_more_keeps_appending_until_the_scope_is_exhausted():
    """一次「加载更多」把还有余量的每一段各推进一页；到没有位置可跟时按钮消失。"""
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条") for index in range(250)])
    widget = _widget(store, limit=100)

    widget.more.click()
    _wait(widget)
    assert widget.rows_list.count() == 200
    assert not widget.more.isHidden(), "还剩 50 条，按钮不该收起来"

    widget.more.click()
    _wait(widget)
    assert widget.rows_list.count() == 250
    assert widget.more.isHidden(), "读完了还留着按钮"

    walked = _queries(store)
    assert [params.get("cursor") for params in walked] == [
        None, None, "cur:user:100", "cur:user:200"], walked
    # 第五次调用（再点一次）不该发查询：按钮已经收起来，判据层也不许自己再翻
    before = len(_queries(store))
    assert widget.page.load_more() is False
    assert len(_queries(store)) == before, "没有位置可跟了，还在发查询"


def test_a_failed_page_keeps_the_cursor_and_says_why():
    """读不到 ≠ 没有更多：失败那一段的游标留着（重试有意义），原因写在页面上。"""
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条") for index in range(150)])
    widget = _widget(store, limit=100)
    store.fail_cursor = True

    widget.more.click()
    _wait(widget)

    assert widget.rows_list.count() == 100, "一次失败不该把已经读到的行弄丢"
    assert not widget.more.isHidden(), "失败就收起按钮 = 用户没有重试的路"
    assert "再读一批没有成功" in widget.note.text(), widget.note.text()

    store.fail_cursor = False
    widget.more.click()
    _wait(widget)

    assert widget.rows_list.count() == 150, "重试没有接着上次的位置读"
    assert "再读一批没有成功" not in widget.note.text(), widget.note.text()
    assert widget.more.isHidden()


def test_the_load_more_button_is_hidden_when_the_service_has_nothing_older():
    store = _FakeMemoryStore([_entry("mem:1", "只有这一条")])
    widget = _widget(store)
    assert widget.more.isHidden(), "服务端没有更早的，按钮一开始就不该出现"
    assert widget.page.can_load_more() is False
    assert widget.page.load_more() is False, "没有更多时不许改窗口大小"


def test_a_server_without_next_cursor_is_treated_as_no_more():
    """老服务端不返回 `nextCursor`：按"没有更多"处理，不崩，也不发没有位置的查询。"""
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条") for index in range(150)],
        next_cursor=False)
    widget = _widget(store, limit=100)
    assert widget.rows_list.count() == 100
    assert widget.page.can_load_more() is False, "没有位置可跟，还说能加载"
    assert widget.more.isHidden()
    assert widget.page.load_more() is False

    assert len(_queries(store)) == 2, f"没有游标就不许再发查询：{_queries(store)}"
    # 服务端自己说了还有更早的（`truncated`），页面照旧如实说，只是没有继续的位置
    assert "另有 50 条更早的没有显示" in widget.page.describe(), widget.page.describe()


def test_load_more_stops_at_the_ceiling_and_still_says_what_is_left():
    """边界：一次开页最多读 `LIMIT_CEILING` 条，到顶就不再翻——页面照旧说出"还有更早的"，
    但不假装还能加载（不设顶，开一次设置页就可能变成整库扫描）。
    """
    module = _module()
    total = module.LIMIT_CEILING + 50
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条") for index in range(total)])
    widget = _widget(store, limit=module.LIMIT_CEILING)
    assert widget.rows_list.count() == module.LIMIT_CEILING
    assert widget.page.can_load_more() is False, "到顶了还说能加载"
    assert widget.more.isHidden()
    assert f"另有 {total - module.LIMIT_CEILING} 条更早的没有显示" in widget.page.describe(), (
        widget.page.describe())
    limits = [params.get("limit") for params in _queries(store)]
    assert max(limits) == module.LIMIT_CEILING, limits


# ---------------------------------------------------------------------------
# 3. 重新打开窗口会重新拉数据
# ---------------------------------------------------------------------------


def test_reopening_the_window_reloads_the_memory_page(tmp_path):
    """窗口已经开着 → 再点入口只 show/raise，记忆页也必须重读（否则别处刚记的要重启才见）。"""
    from pet.assistant import ai_settings_entry
    from pet.config import Config

    _qapp()

    class _Owner:
        """入口那边只认"挂窗口的那只控件"：一个 `_ai_settings_window` 属性就够了。"""

        def __init__(self):
            self.config = Config(base=tmp_path / "config-root")

    store = _FakeMemoryStore([_entry("mem:1", "第一次打开就有的那条")])
    owner = _Owner()
    window = ai_settings_entry.open_window(owner, link=store)
    try:
        assert window.memory_widget is not None
        _wait(window.memory_widget)
        first = len(_queries(store))
        assert first >= 1, "打开时没有读一次记忆"
        assert "mem:1" in [row.id for row in window.memory_widget.page.rows()]

        # 别处（对话里）刚记下一条：再点一次入口必须看得见它。
        store.entries.append(_entry("mem:9", "刚记下的一条"))

        again = ai_settings_entry.open_window(owner, link=store)
        _wait(again.memory_widget)
        assert again is window, "第二次点入口不许再建一扇窗"
        assert len(_queries(store)) > first, "重新打开没有重新拉数据"
        assert "mem:9" in [row.id for row in window.memory_widget.page.rows()], (
            "重新打开之后页面上还是旧的那批")
    finally:
        window.deleteLater()


# ---------------------------------------------------------------------------
# 4. 客户端：`cursor` 进、`nextCursor` 出（判据层翻页的唯一凭据）
# ---------------------------------------------------------------------------


def _service(store):
    from pet.chat.memory_client import HarnessMemoryService

    return HarnessMemoryService(store)


def test_the_client_sends_cursor_and_reads_next_cursor():
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条") for index in range(150)])
    service = _service(store)

    page = service.query(scope="user", limit=100, include_archived=True)
    assert len(page.entries) == 100
    assert page.truncated == 50
    assert page.next_cursor == "cur:user:100", page.next_cursor
    assert "cursor" not in store.calls[-1][1], (
        "从头开始的查询不该带一个空位置：老服务端也不认这个键")

    second = service.query(scope="user", limit=100, cursor=page.next_cursor)
    assert [entry.id for entry in second.entries] == [f"mem:{index}" for index in range(100, 150)]
    assert second.next_cursor == "", "读完这一页就没有位置了"
    assert store.calls[-1][1]["cursor"] == "cur:user:100"


def test_the_client_treats_a_reply_without_next_cursor_as_no_more():
    store = _FakeMemoryStore(
        [_entry(f"mem:{index}", f"第 {index} 条") for index in range(150)],
        next_cursor=False)
    page = _service(store).query(scope="user", limit=100)
    assert page.next_cursor == "", "老服务端没有下一个位置，就是没有更多"
    assert page.truncated == 50, "但被裁掉的条数照旧如实搬过来"


def test_the_client_treats_a_null_next_cursor_as_no_more():
    store = _FakeMemoryStore([_entry("mem:1", "只有这一条")])
    page = _service(store).query(scope="user", limit=100)
    assert page.next_cursor == ""



def test_local_short_time_and_recoverable_rows_below_active_memory():
    from datetime import datetime

    from PySide6.QtWidgets import QPushButton

    _qapp()
    module = _module()
    stamp = "2026-11-16T08:00:00.000Z"
    deleted = _entry("memory:deleted", "已删除的条目", status=module.STATUS_ARCHIVED)
    from tests.test_assistant_memory_page_mutation import _FakeMemoryStore as MutationStore

    store = MutationStore([_entry("memory:active", "保留的条目", observedAt=stamp), deleted])
    widget = module.MemoryWidget(module.MemoryPage(store))
    _wait(widget)
    widget.widget.show()
    try:
        local = datetime.fromisoformat(stamp).astimezone()
        # 观察时间在**次行**（`memory-row-meta-<id>`）：B5 之后它不再单独占一列。
        meta = widget.rows_list.row_widget(0).meta_label.text()
        assert f"{local.month}月{local.day}日 {local:%H:%M}" in meta, meta
        assert widget.rows_list.count() == 1
        assert widget.trash_group.title_label.text() == "已删除 1 条"
        assert not widget.trash_list.isVisibleTo(widget.widget)
        widget.trash_group.set_detail_open(True)
        assert widget.trash_list.isVisibleTo(widget.widget)
        assert widget.rows_list.count() == 1
        action = widget.trash_list.action_button(0)
        assert isinstance(action, QPushButton) and action.text() == "恢复"
        action.click()
        _wait(widget)
        assert widget.trash_group.title_label.text() == "已删除 0 条"
        assert widget.trash_list.count() == 0
        assert widget.rows_list.count() == 2
        assert store.entries[deleted["id"]]["status"] == "active"
    finally:
        widget.widget.close()
