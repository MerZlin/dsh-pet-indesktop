# -*- coding: utf-8 -*-
"""记忆页的**用户纠错**（N06 第 5 项，2026-11-17）：删除 / 恢复 / 回收站。

这一页原来只读：用户能看见"记了什么"，记错了却没法改。本文件钉住补上的那一半：

1. 点「删除」发出去的 `memory.mutate` 帧与契约**逐键一致**——`mutationId` / `operation` /
   `entryId` / `expectedRevision` 四个键（`crates/pet-harness/src/memory_service.rs::mutate`
   只认这些；`draft` 是 add/revise 才带的，`forget` 带上就是多余字段），动作名 `forget` /
   `restore` 与 `MemoryOperation` 的 `as_str()` 逐字相同。
2. 删除成功后，条目从主表移到列表底部默认收起的「已删除 N 条」；展开后可以「恢复」。
   服务端 `forget` 写的是 `archived` + 30 天 `retainUntil`，没有抹掉条目。
3. 恢复之后回到主表（`active`）。
4. 服务端 `refused` / 传输失败：原因**看得见**，而且条目必须留在主表。
5. 外部来源（`origin` 不在本机闭集里）的行只读：没有按钮，判据层也不发帧。

替身是个"真出帧"的假服务端：收到什么参数就按 `pet-store` 的语义改自己的状态
（`forget` → `archived` + `retainUntil`；`restore` → `active`；版本 +1），所以"改完回读"
那一步真的读到了变化，而不是被替身提前喂了答案。
"""
from __future__ import annotations

import contextlib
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
    """延迟导入：判据层/控件壳都在这一个模块里（先红时逐条失败，而不是收集期就炸）。"""
    from pet.assistant import memory_page

    return memory_page


def _entry(entry_id: str = "mem:1", **overrides) -> dict:
    entry = {
        "id": entry_id,
        "scope": "user",
        "scopeId": "user:profile",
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
    return entry


class _FakeMemoryStore:
    """假服务端：按 `pet-store` 的语义改状态，并记下每一帧（真出帧，不猜参数）。"""

    def __init__(self, entries=None, *, refuse: str = "", explode: str = ""):
        self.entries = {entry["id"]: dict(entry) for entry in (entries or [])}
        self.calls: list[tuple[str, dict]] = []
        self.refuse = refuse      # 非空 = 每次 mutate 都回 refused（reason 就是这个值）
        self.explode = explode    # 非空 = 每次 mutate 直接抛传输异常

    # ------------------------------------------------------------- 传输
    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceId": "ws:one"}
        if method == "memory.query":
            return self._query(payload)
        if method == "memory.mutate":
            return self._mutate(payload)
        raise AssertionError(f"记忆页不该发 {method}")

    # ------------------------------------------------------------- 服务端语义
    def _query(self, params):
        scope = params.get("scope")
        statuses = {"active", "conflicted"}
        if params.get("includeArchived"):
            statuses.add("archived")
        rows = [
            dict(entry) for entry in self.entries.values()
            if entry["scope"] == scope and entry["status"] in statuses
        ]
        return {"kind": "memoryQuery", "entries": rows, "truncated": 0, "scopes": [scope]}

    def _mutate(self, params):
        if self.explode:
            raise RuntimeError(self.explode)
        entry = self.entries[params["entryId"]]
        if self.refuse:
            return {"kind": "memoryMutation", "outcome": "refused",
                    "reason": self.refuse, "detail": "credential_pattern"}
        expected = params.get("expectedRevision")
        if expected is not None and int(expected) != int(entry["revision"]):
            return {"kind": "memoryMutation", "outcome": "conflict",
                    "currentRevision": entry["revision"], "entry": dict(entry)}
        if params["operation"] == "forget":
            entry["status"] = "archived"
            entry["retainUntil"] = "2026-12-17T00:00:00.000Z"
        elif params["operation"] == "restore":
            entry["status"] = "active"
            entry["retainUntil"] = None
        else:
            raise AssertionError(f"记忆页发了不该发的动作 {params['operation']}")
        entry["revision"] = int(entry["revision"]) + 1
        return {"kind": "memoryMutation", "outcome": "applied", "entry": dict(entry)}


def _wait(widget, budget: float = 5.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _widget(store):
    _qapp()
    module = _module()
    widget = module.MemoryWidget(module.MemoryPage(store))
    _wait(widget)
    return widget


def _table_texts(list_widget) -> list[str]:
    """这一组列表现在画着的主行正文（B5：行结构取代了表格，定位点换成 `memory-row-*`）。"""
    return list_widget.texts()


def _action_button(list_widget, text: str):
    """按主行正文找到那一行的动作按钮（只读行没有按钮，返回 None）。"""
    row = next((row for row in list_widget.rows if row.text_label.text() == text), None)
    return row.action_button if row is not None else None


def _mutate_frames(store) -> list[dict]:
    return [params for method, params in store.calls if method == "memory.mutate"]


# ---------------------------------------------------------------------------
# 1. 出帧与契约逐键一致
# ---------------------------------------------------------------------------


def test_clicking_delete_sends_the_contract_frame():
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store)

    button = _action_button(widget.rows_list, _entry()["text"])
    assert button is not None, "能删的行没有按钮"
    assert button.text() == "移入回收站"
    button.click()
    _wait(widget)

    frames = _mutate_frames(store)
    assert len(frames) == 1, store.calls
    frame = frames[0]
    # `memory_service.rs::mutate` 读的正是这四个键；`draft` 只有 add/revise 才带。
    assert set(frame) == {"mutationId", "operation", "entryId", "expectedRevision"}, frame
    assert frame["operation"] == "forget"
    assert frame["entryId"] == "mem:1"
    assert frame["expectedRevision"] == 2, "改的版本必须是我读到的那一版（CAS）"
    mutation_id = frame["mutationId"]
    assert isinstance(mutation_id, str) and mutation_id.startswith("mem:"), mutation_id


# ---------------------------------------------------------------------------
# 2. 删除后只在同页底部的折叠区提供恢复动作
# ---------------------------------------------------------------------------


def test_a_deleted_row_moves_to_the_collapsed_recycle_table_and_offers_restore():
    entry = _entry()
    kept = _entry("mem:2", text="这条记忆应留在主表")
    store = _FakeMemoryStore([entry, kept])
    widget = _widget(store)
    assert all(params.get("includeArchived") is True
               for method, params in store.calls if method == "memory.query"), \
        "不带 includeArchived 就看不见删掉的那些，用户也就没地方点恢复"

    _action_button(widget.rows_list, entry["text"]).click()
    _wait(widget)

    assert _table_texts(widget.rows_list) == [kept["text"]]
    assert widget.trash_group.title_label.text() == "已删除 1 条"
    # 三条组的顺序没变：已有记忆 → 记一条 → 已删除（回收站永远压在最后，且默认收起）。
    # 2026-11-22：第一组改名「已有记忆」（页名是「记忆」，组名不再跟着叫同一个词），
    # 页首那段说明住进了「记住范围」那一行，所以 `page_view.groups` 里只有这三组。
    assert [group.title_label.text() for group in widget.page_view.groups
            if getattr(group, "title_label", None) is not None] == [
                "已有记忆", "记一条", "已删除 1 条"]
    assert widget.trash_group.isVisibleTo(widget.widget)
    assert not widget.trash_group.detail_open()
    assert not widget.trash_list.isVisibleTo(widget.widget)
    assert "已移入回收站" in widget.note.text(), widget.note.text()

    widget.trash_group.set_detail_open(True)
    assert widget.trash_list.isVisibleTo(widget.widget)
    assert _table_texts(widget.trash_list) == [entry["text"]]
    button = _action_button(widget.trash_list, entry["text"])
    assert button is not None and button.text() == "恢复", "删掉的行没有恢复动作"
    assert button.isVisibleTo(widget.widget)
    row = next(row for row in widget.page.rows() if row.id == entry["id"])
    assert (row.status, row.retained_date, row.revision) == ("archived", "2026-12-17", 3)


# ---------------------------------------------------------------------------
# 3. 恢复之后回到正常态
# ---------------------------------------------------------------------------


def test_restoring_brings_the_row_back_to_active():
    entry = _entry()
    store = _FakeMemoryStore([entry])
    widget = _widget(store)
    _action_button(widget.rows_list, entry["text"]).click()
    _wait(widget)

    widget.trash_group.set_detail_open(True)
    restore = _action_button(widget.trash_list, entry["text"])
    assert restore is not None and restore.text() == "恢复"
    restore.click()
    _wait(widget)

    assert _table_texts(widget.rows_list) == [entry["text"]]
    assert _table_texts(widget.trash_list) == []
    assert widget.trash_group.title_label.text() == "已删除 0 条"
    assert _action_button(widget.rows_list, entry["text"]).text() == "移入回收站"
    assert [(row.id, row.status, row.revision) for row in widget.page.rows()] == [
        (entry["id"], "active", 4),
    ]
    assert "已恢复这条记忆" in widget.note.text(), widget.note.text()

    frames = _mutate_frames(store)
    assert [frame["operation"] for frame in frames] == ["forget", "restore"]
    assert frames[1]["expectedRevision"] == 3, "恢复要用删除之后回读到的那一版（CAS）"


# ---------------------------------------------------------------------------
# 4. 失败：原因看得见，行不被涂成已删除
# ---------------------------------------------------------------------------


def test_a_refused_delete_is_visible_and_the_row_stays_in_the_main_table():
    entry = _entry()
    store = _FakeMemoryStore([entry], refuse="credential")
    widget = _widget(store)
    _action_button(widget.rows_list, entry["text"]).click()
    _wait(widget)

    note = widget.note.text()
    assert "移入回收站没有成功" in note, note
    assert "credential" in note, f"拒绝的原因没有写出来：{note}"
    assert "credential_pattern" in note, f"detail（模式名）也丢了：{note}"
    assert widget.note.isVisibleTo(widget.widget), "失败原因写在上面却被藏起来了"
    assert _table_texts(widget.rows_list) == [entry["text"]]
    assert _table_texts(widget.trash_list) == []
    assert _action_button(widget.rows_list, entry["text"]).text() == "移入回收站"


def test_a_transport_failure_is_visible_and_the_row_stays_active():
    entry = _entry()
    store = _FakeMemoryStore([entry], explode="connection reset by peer")
    widget = _widget(store)
    _action_button(widget.rows_list, entry["text"]).click()
    _wait(widget)

    note = widget.note.text()
    assert "移入回收站没有成功" in note, note
    assert "connection reset by peer" in note, note
    assert widget.note.isVisibleTo(widget.widget)
    assert _table_texts(widget.rows_list) == [entry["text"]]
    assert _table_texts(widget.trash_list) == []
    assert _action_button(widget.rows_list, entry["text"]).text() == "移入回收站"


# ---------------------------------------------------------------------------
# 5. 外部来源只读
# ---------------------------------------------------------------------------


def test_a_row_from_an_external_origin_is_read_only():
    store = _FakeMemoryStore([_entry(origin="external_agent")])
    widget = _widget(store)

    row = widget.rows_list.row_widget(0)
    assert row.readonly_label.text() == "只读", row.readonly_label.text()
    assert "外部来源" in row.readonly_label.toolTip(), row.readonly_label.toolTip()
    assert row.action_button is None

    # 判据层同样不许偷偷发帧（界面没有按钮不等于判据层没有入口）
    page = widget.page
    assert page.apply(page.rows()[0], "forget") is False
    assert _mutate_frames(store) == []
    assert "只读" in page.action_message(), page.action_message()


# ---------------------------------------------------------------------------
# 6. 状态来自回读：后端（别处）改了，页面重读一次就跟着变
# ---------------------------------------------------------------------------


def test_a_reload_shows_the_state_the_backend_really_holds():
    entry = _entry()
    store = _FakeMemoryStore([entry])
    widget = _widget(store)
    _action_button(widget.rows_list, entry["text"]).click()
    _wait(widget)
    assert _table_texts(widget.rows_list) == []
    widget.trash_group.set_detail_open(True)
    assert widget.trash_list.isVisibleTo(widget.widget)
    assert _table_texts(widget.trash_list) == [entry["text"]]

    # 别处（另一扇窗 / 服务端自己）把它恢复了：页面重读一次必须跟着走，
    # 而不是继续显示自己上次那张脸。
    store.entries[entry["id"]].update(status="active", retainUntil=None, revision=9)
    widget.reload()
    _wait(widget)

    assert _table_texts(widget.rows_list) == [entry["text"]]
    assert _table_texts(widget.trash_list) == []
    assert widget.trash_group.title_label.text() == "已删除 0 条"
    assert _action_button(widget.rows_list, entry["text"]).text() == "移入回收站"
    assert [(row.id, row.status, row.revision) for row in widget.page.rows()] == [
        (entry["id"], "active", 9),
    ]


# ---------------------------------------------------------------------------
# 6. 「本轮记忆」整行藏回去之后，本组高必须在同一轮内回到基准
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _shown(store=None, *, widget=None, width: int = 940, height: int = 680):
    """把这一页真的挂到一个窗口上：隐藏的控件量不出高（`height()` 停在旧值）。

    `store` 走标准造法；要注入时钟的用例自己造好 `widget` 传进来。
    """
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    app = _qapp()
    if widget is None:
        widget = _widget(store)
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(widget.widget)
    host.resize(width, height)
    host.show()
    app.processEvents()
    try:
        yield widget
    finally:
        host.close()
        host.deleteLater()
        app.processEvents()


def test_hiding_the_turn_audit_row_gives_the_list_group_height_back():
    """「本轮记忆」整行藏回去之后，本组（`记忆` 组）的高必须**在同一轮内**回到基准。

    缺陷现场（`QT_QPA_PLATFORM=offscreen`，940×680 实测）：撤掉回合上下文之后
    `turn_row.hide()` 只让行**自己**重排，组是 `Fixed` 纵向策略、父布局把上一次算出的
    `sizeHint` 当成这一格的缓存 ⇒ 组高停在"带这一行"的 208 上（基准 152），要再跑 3 轮
    `processEvents`（`[208, 208, 208, 152]`）才收回去。那一截空白就画在组底。

    口径与 `settings_rows.SettingsRow.sync_height` 的先例一致：页里只负责"改完显隐叫一次
    行原语"，判据只按**本组**自己的高量，不掺页里的算术。
    """
    with _shown(_FakeMemoryStore([_entry()])) as widget:
        app = _qapp()
        group = widget.list_group
        base = group.height()

        widget.page.set_turn_context("session:one", "turn:one")
        widget.refresh()
        app.processEvents()
        assert widget.turn_row.isVisibleTo(widget.widget), "回合在的时候这一行要出现"
        shown = group.height()
        assert shown > base, ("没有回合的那一态本来就该更矮", base, shown)

        widget.page.set_turn_context("", "")
        widget.refresh()
        app.processEvents()
        assert not widget.turn_row.isVisibleTo(widget.widget)
        assert group.height() == base, (
            "行藏回去之后本组高必须精确回到基准，不许留着那一截空白"
            f"（基准 {base}，实测 {group.height()}）")

        # 反方向再来一遍：不是"第一次碰巧对了"，而是每一次都收得回去
        widget.page.set_turn_context("session:one", "turn:two")
        widget.refresh()
        app.processEvents()
        assert group.height() == shown, (group.height(), shown)
        widget.page.set_turn_context("", "")
        widget.refresh()
        app.processEvents()
        assert group.height() == base, (base, group.height())


# ---------------------------------------------------------------------------
# 7. 另外三处同型显隐（扫出来补修的）：行内折叠、加载更多、反悔行
# ---------------------------------------------------------------------------


class _Clock:
    """注入的时钟（判据层读它、用例推它：10 秒反悔窗口不靠 sleep）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


def test_collapsing_the_inline_disclosure_gives_the_add_group_height_back():
    """「记一条 › 类型与范围」那枚行内折叠收起来之后，本组高必须回到基准。

    这一处是 `settings_sections.disclosure()` 那一支（四页共用），缺陷形态与组级折叠一
    模一样：实测 172 → 104 要 3 轮 `processEvents` 才收（`[172, 172, 172, 104]`）。
    """
    with _shown(_FakeMemoryStore([_entry()])) as widget:
        app = _qapp()
        group = widget.add_group
        base = group.height()
        widget.options_button.setChecked(True)         # 与用户点击同一条路径
        app.processEvents()
        opened = group.height()
        assert opened > base, (base, opened)
        widget.options_button.setChecked(False)
        app.processEvents()
        assert group.height() == base, (
            "行内折叠收起来之后本组高必须精确回到基准"
            f"（基准 {base}，实测 {group.height()}）")
        widget.options_button.setChecked(True)
        app.processEvents()
        assert group.height() == opened, (group.height(), opened)
        widget.options_button.setChecked(False)
        app.processEvents()
        assert group.height() == base, (base, group.height())


def test_hiding_load_more_gives_the_list_group_height_back():
    """「加载更多」收起来之后，本组高必须精确回到"没有下一页"的基准（实测要 3 轮才收）。"""
    with _shown(_FakeMemoryStore([_entry()])) as widget:
        app = _qapp()
        group = widget.list_group
        assert not widget.more.isVisibleTo(widget.widget), "这一段本来就没有下一页"
        base = group.height()

        widget.page.can_load_more = lambda: True
        widget.refresh()
        app.processEvents()
        assert widget.more.isVisibleTo(widget.widget)
        shown = group.height()
        assert shown > base, ("有下一页时本组应当多出一枚「加载更多」", base, shown)

        widget.page.can_load_more = lambda: False
        widget.refresh()
        app.processEvents()
        assert not widget.more.isVisibleTo(widget.widget)
        assert group.height() == base, (
            "「加载更多」收起来之后本组高必须精确回到基准"
            f"（基准 {base}，实测 {group.height()}）")

        widget.page.can_load_more = lambda: True
        widget.refresh()
        app.processEvents()
        assert group.height() == shown, (group.height(), shown)
        widget.page.can_load_more = lambda: False
        widget.refresh()
        app.processEvents()
        assert group.height() == base, (base, group.height())


def test_the_undo_row_gives_the_list_group_height_back():
    """反悔行里那枚「撤销」收起来之后，本组高必须**当轮就结算完**（不许再欠事件循环几轮）。

    这一处的基准不能"回到上膛前"：过期的同时那句话也换成了「去哪儿找回」，内容本来就变
    了。所以判据取"翻面那一刻的高 == 再跑三轮事件循环之后的高"——也就是**不再欠几轮**，
    这正是缺陷的形态（实测修前 209 → 201 要 3 轮才收，那一截死白画在组底）。
    时钟是注入的：走产品路径 `tick_undo` → `_sync_undo`，不 sleep。
    """
    clock = _Clock()
    module = _module()
    built = module.MemoryWidget(
        module.MemoryPage(_FakeMemoryStore([_entry(), _entry("mem:2", text="二")]),
                          clock=clock))
    _wait(built)
    with _shown(widget=built) as widget:
        app = _qapp()
        group = widget.list_group
        widget._act("mem:1")                       # 删一条 → 反悔行出现、撤销量上膛
        _wait(widget)
        assert widget.undo_button.isVisibleTo(widget.widget)
        clock.advance(11.0)
        widget.tick_undo()                         # 窗口过去 → 那一枚「撤销」收起来
        assert not widget.undo_button.isVisibleTo(widget.widget)
        settled_at_once = group.height()
        for _ in range(3):
            app.processEvents()
        assert group.height() == settled_at_once, (
            "「撤销」收起来这一下没有当轮结算，本组高还在欠事件循环"
            f"（翻面那一刻 {settled_at_once}，三轮之后 {group.height()}）")
