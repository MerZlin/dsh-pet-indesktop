# -*- coding: utf-8 -*-
"""记忆页的**删除后 10 秒撤销**（4.5 无遗漏台账 D4，2026-11-18）。

现场（`pet/assistant/memory_page.py` 修前 + `grep 撤销` = 0）：删除动作只有 `forget`（写归档 + 30 天
`retainUntil`）与 `restore`（回收站里再点一次），**删错了没有任何页内反悔的路**——用户得先
知道"回收站是同页的一个勾选框"，再去一堆行里找回刚才那条。这一批补的就是那 10 秒。

四条判据：

1. **页内一条条，不是弹窗。** 删除成功后页面自己多一条可见的反悔行
   `已删除 1 条（还有 9 秒）· 撤销`；它住在记忆页里（`parent()` 是页面控件），不是
   `QMessageBox`／另一扇窗。
2. **撤销走既有写口，并且真的回读。** 撤销发的是 `memory.mutate` 的 `restore`
   （`pet/chat/memory_client.py` 唯一那份客户端），版本号取**删除后回读到的**那一版；
   撤销完那一行的状态真的变回有效——判据是回读，不是按钮变灰。
3. **10 秒 / 切页之后转成"去哪儿找回"。** 到点或页面切走就收掉「撤销」，换成
   「撤销时间已过：它在回收站（勾「只看已删除（回收站）」…点那一行的「恢复」也能找回）」。
4. **同一时刻只有一个倒计时，而且不许假装撤销成功。** 连删两条只留最近那次（上一条当场
   落成"只能在回收站找回"，两个倒计时互相抢是不允许的）；写失败／超时后点撤销，必须说
   清楚没成功、原因在哪儿，绝不能显示成"已撤销"。

时间不进真实等待：判据层（`pet/assistant/memory_undo.py`，零 Qt）的时钟是注入的，Qt 壳的
`tick_undo()` 由用例直接推进假时钟后调用——10 秒的窗口是常量，`DEFAULT_UNDO_SECONDS` 钉住。
"""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

_APP: list = []
ROOT = Path(__file__).resolve().parents[1]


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
    """延迟导入：判据层/控件壳都在这一个模块里（先红时逐条失败，不是收集期就炸）。"""
    from pet.assistant import memory_page, settings_copy

    return memory_page


def _undo_module():
    from pet.assistant import memory_undo

    return memory_undo


class _Clock:
    """注入的时钟（判据层读它，用例推它——不 sleep，10 秒窗口照旧是 10 秒）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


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


def _widget(store, *, clock=None, seconds=None):
    """页对象拿注入的时钟（判据层判时间），控件壳只是照它画。"""
    _qapp()
    module = _module()
    page = module.MemoryPage(store, undo_seconds=seconds, clock=clock)
    widget = module.MemoryWidget(page)
    _wait(widget)
    return widget


def _action_button(list_widget, entry_id: str):
    """按 entry id 找那一行的动作按钮（B5 的定位点：`memory-row-action-<id>`）。"""
    row = list_widget.row_for(entry_id)
    return row.action_button if row is not None else None


def _table_texts(list_widget):
    return list_widget.texts()


def _assert_in_bin(widget, entry_id, text, *, count=1):
    assert widget.trash_group.title_label.text() == f"已删除 {count} 条"
    assert widget.trash_group.isVisibleTo(widget.widget)
    assert text not in _table_texts(widget.rows_list)
    if not widget.trash_group.detail_open():
        assert not widget.trash_list.isVisibleTo(widget.widget)
        widget.trash_group.set_detail_open(True)
    assert widget.trash_list.isVisibleTo(widget.widget)
    assert text in _table_texts(widget.trash_list)
    button = _action_button(widget.trash_list, entry_id)
    assert button.text() == "恢复"
    return button


def _assert_active(widget, entry_id, text, *, deleted=0):
    assert text in _table_texts(widget.rows_list)
    assert text not in _table_texts(widget.trash_list)
    assert widget.trash_group.title_label.text() == f"已删除 {deleted} 条"
    # 行内动作的措辞是「移入回收站」——这套存储的 `forget` 不是永久删除（档案还在，
    # 查询带 includeArchived 才看得见），和模型页真的删干净不是一回事。措辞变了，行为没变。
    action = _action_button(widget.rows_list, entry_id)
    from pet.assistant import settings_copy

    assert action.text() == settings_copy.MEMORY_ROW_DELETE == "移入回收站", action.text()
    assert action.property("memoryForget") is True, (
        "行内动作没有标出「这是移入回收站」那一档", action.property("memoryForget"))


def _revision(widget, entry_id):
    return next(row.revision for row in widget.page.rows() if row.id == entry_id)


def _mutate_frames(store) -> list[dict]:
    return [params for method, params in store.calls if method == "memory.mutate"]


def _bar(widget) -> str:
    """页内那条反悔行**整条**读出来（文字 + 右边那枚「撤销」）。"""
    text = widget.undo_bar.text()
    if not widget.undo_button.isHidden():
        return f"{text}· 撤销"
    return text


# ---------------------------------------------------------------------------
# 1. 判据层：10 秒窗口、第一帧 9 秒、只留最近一次
# ---------------------------------------------------------------------------


def test_the_undo_window_is_ten_seconds_and_the_first_frame_reads_nine():
    module = _undo_module()
    assert module.DEFAULT_UNDO_SECONDS == 10.0, (
        f"撤销窗口必须是 10 秒，现在是 {module.DEFAULT_UNDO_SECONDS}")

    clock = _Clock()
    tray = module.UndoTray(clock=clock)
    tray.arm("mem:1", text="这个仓库用 pytest -q 就够")
    # 起算瞬间的剩余恰好是 10.000（数学边界）；真实时钟上 arm() 与第一次重画之间必然过去
    # 了微秒级时间（中间还有一次回读），所以用户看到的第一帧就是 9 秒。
    clock.advance(0.001)

    assert tray.armed() is True
    assert tray.bar_text() == "已删除 1 条（还有 9 秒）· 撤销", tray.bar_text()

    clock.advance(4.0)
    assert tray.bar_text() == "已删除 1 条（还有 5 秒）· 撤销", tray.bar_text()

    clock.advance(4.999)
    assert tray.armed() is True, "还差 1 秒就到窗口末尾，这时候不该已经收掉"
    assert tray.bar_text() == "已删除 1 条（还有 1 秒）· 撤销", tray.bar_text()

    clock.advance(0.5)
    assert tray.bar_text() == "已删除 1 条（还有 1 秒）· 撤销", (
        f"最后一秒里显示的数字不许掉到 0：{tray.bar_text()}")

    clock.advance(0.5)
    assert tray.armed() is False, "10 秒到了还挂着「撤销」就是一句假话"
    assert tray.pending() is None


def test_only_the_latest_delete_keeps_an_undo():
    """连删两条不许出现两个并行倒计时（它们会互相抢同一行「撤销」）。"""
    module = _undo_module()
    clock = _Clock()
    tray = module.UndoTray(clock=clock)

    tray.arm("mem:1")
    clock.advance(3.0)
    tray.arm("mem:2")

    pending = tray.pending()
    assert pending is not None and pending.entry_id == "mem:2", pending
    text = tray.bar_text()
    assert text.count("秒）") == 1, f"出现了不止一个倒计时：{text}"
    assert text.startswith("已删除 1 条（还有 "), text
    # 上一条的下场也必须当面说清（它已经不能撤销了，只在回收站里）
    assert "顶掉" in text and "回收站" in text, text


def test_the_expired_bar_says_where_the_row_went():
    module = _undo_module()
    clock = _Clock()
    tray = module.UndoTray(clock=clock)
    tray.arm("mem:1")
    clock.advance(10.0)
    tray.expire()

    text = tray.bar_text()
    assert "撤销时间已过" in text, text
    assert "回收站" in text, f"没有说清去哪儿找回：{text}"
    assert "恢复" in text, f"没有给出可操作的那一步：{text}"
    assert "· 撤销" not in text, text
    assert "已撤销" not in text, "过期不是撤销成功，不许这么写"


def test_leaving_the_page_ends_the_undo_and_says_so():
    module = _undo_module()
    tray = module.UndoTray(clock=_Clock())
    tray.arm("mem:1")
    tray.expire(reason=module.REASON_HIDDEN)

    text = tray.bar_text()
    assert "页面切走" in text, text
    assert "回收站" in text, text
    assert tray.armed() is False


def test_a_failed_undo_is_never_reported_as_success():
    module = _undo_module()
    tray = module.UndoTray(clock=_Clock())
    tray.arm("mem:1")

    tray.settle(ok=False, detail="恢复没有成功：服务端拒绝了这次修改，原因是 credential"
                                 "（credential_pattern）。这条记忆原样留着。")
    text = tray.bar_text()
    assert "撤销没有成功" in text, text
    assert "已撤销" not in text, f"撤销失败却写成了成功：{text}"
    assert "credential" in text, f"失败原因丢了：{text}"
    assert "恢复没有成功" not in text, f"两层面包屑式失败句读不通：{text}"
    assert "回收站" in text, "失败之后那条记忆在哪儿，要说清楚"

    tray.arm("mem:2")
    tray.settle(ok=True)
    text = tray.bar_text()
    assert "已撤销" in text and "重新算作当前事实" in text, text
    assert "没有成功" not in text, text


def test_the_undo_module_stays_free_of_qt():
    """判据层零 Qt：10 秒的窗口、措辞与状态机要能在没有窗口的进程里单独验。"""
    source = (ROOT / "pet" / "assistant" / "memory_undo.py").read_text(encoding="utf-8")
    assert "PySide6" not in source, "判据层引入了 Qt，破坏纯函数层定位"


# ---------------------------------------------------------------------------
# 2. Qt 壳：删掉之后页内那条反悔行（不是弹窗）
# ---------------------------------------------------------------------------


def test_deleting_a_row_shows_an_in_page_undo_bar():
    clock = _Clock()
    widget = _widget(_FakeMemoryStore([_entry()]), clock=clock)
    assert widget.undo_bar.isHidden(), "还没删东西就挂着一条反悔行"

    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)
    clock.advance(0.001)
    widget.tick_undo()

    _assert_in_bin(widget, "mem:1", _entry()["text"])
    assert not widget.undo_bar.isHidden(), "删掉了却没有页内的反悔行"
    assert _bar(widget) == "已删除 1 条（还有 9 秒）· 撤销", _bar(widget)
    # 页内：它的父就是记忆页那块控件，不是另一扇窗 / 一个模态框
    assert widget.widget.isAncestorOf(widget.undo_bar)
    assert widget.undo_bar.window() is widget.widget.window()
    assert type(widget.undo_button).__name__ == "QPushButton"
    assert not widget.undo_button.isHidden(), "反悔行上那枚「撤销」没有出来"


def test_clicking_undo_really_restores_the_row_through_memory_mutate():
    clock = _Clock()
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store, clock=clock)
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)
    _assert_in_bin(widget, "mem:1", _entry()["text"])
    assert _revision(widget, "mem:1") == 3, "删除之后应该回读到第 3 版"

    widget.undo_button.click()
    _wait(widget)

    frames = _mutate_frames(store)
    assert [frame["operation"] for frame in frames] == ["forget", "restore"], frames
    assert frames[1]["entryId"] == "mem:1", frames[1]
    assert frames[1]["expectedRevision"] == 3, (
        f"撤销必须用删除之后回读到的那一版（CAS）：{frames[1]}")
    assert set(frames[1]) == {"mutationId", "operation", "entryId", "expectedRevision"}, (
        f"撤销发的帧与契约不一致：{frames[1]}")

    # 状态是**回读**出来的：那一行真的回到有效，版本 +1
    _assert_active(widget, "mem:1", _entry()["text"])
    assert _revision(widget, "mem:1") == 4
    assert widget.undo_bar.isHidden() or "· 撤销" not in _bar(widget), _bar(widget)


def test_the_undo_bar_ticks_down_and_turns_into_a_pointer_to_the_recycle_bin():
    clock = _Clock()
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store, clock=clock)
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)

    clock.advance(4.001)
    widget.tick_undo()
    assert _bar(widget) == "已删除 1 条（还有 5 秒）· 撤销", _bar(widget)

    clock.advance(6.0)
    widget.tick_undo()
    assert not widget.undo_bar.isHidden(), "过期之后那一行说明还要留着（去哪儿找回）"
    assert "撤销时间已过" in widget.undo_bar.text(), widget.undo_bar.text()
    assert "回收站" in widget.undo_bar.text(), widget.undo_bar.text()
    assert widget.undo_button.isHidden(), "过期了还留着「撤销」就是一句假话"
    # 过期只是收掉反悔的机会，**不改**任何状态：那一行照旧在回收站
    _assert_in_bin(widget, "mem:1", _entry()["text"])
    assert [frame["operation"] for frame in _mutate_frames(store)] == ["forget"]


def test_the_undo_does_not_lie_when_the_restore_fails():
    clock = _Clock()
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store, clock=clock)
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)

    store.refuse = "credential"
    widget.undo_button.click()
    _wait(widget)

    text = widget.undo_bar.text()
    assert "撤销没有成功" in text, text
    assert "已撤销" not in text, f"撤销失败却写成了成功：{text}"
    assert "credential" in text, f"失败原因没有写出来：{text}"
    _assert_in_bin(widget, "mem:1", _entry()["text"])
    assert [frame["operation"] for frame in _mutate_frames(store)] == ["forget", "restore"]


def test_a_second_delete_leaves_one_countdown_and_the_first_row_in_the_bin():
    clock = _Clock()
    store = _FakeMemoryStore([_entry("mem:1"), _entry("mem:2", text="报告先给结论")])
    widget = _widget(store, clock=clock)

    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)
    clock.advance(2.0)
    _action_button(widget.rows_list, "mem:2").click()
    _wait(widget)
    clock.advance(0.001)
    widget.tick_undo()

    text = _bar(widget)
    assert text.count("秒）") == 1, f"出现了两个并行倒计时：{text}"
    assert text.startswith("已删除 1 条（还有 9 秒）"), text
    assert "顶掉" in text and "回收站" in text, text

    widget.undo_button.click()
    _wait(widget)

    frames = _mutate_frames(store)
    assert [frame["entryId"] for frame in frames] == ["mem:1", "mem:2", "mem:2"], frames
    _assert_in_bin(widget, "mem:1", _entry()["text"])
    _assert_active(widget, "mem:2", "报告先给结论", deleted=1)


def test_switching_the_page_away_ends_the_undo():
    clock = _Clock()
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store, clock=clock)
    widget.widget.show()
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)
    assert "· 撤销" in _bar(widget)

    widget.widget.hide()
    widget.tick_undo()

    assert "页面切走" in widget.undo_bar.text(), widget.undo_bar.text()
    assert "回收站" in widget.undo_bar.text(), widget.undo_bar.text()
    assert widget.undo_button.isHidden()
    assert [frame["operation"] for frame in _mutate_frames(store)] == ["forget"]


def test_clicking_undo_after_the_window_passed_sends_nothing_and_says_so():
    """超时之后那枚按钮已经收起来了；判据层自己也不许把过期当成撤销成功。"""
    clock = _Clock()
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store, clock=clock)
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)

    clock.advance(10.0)
    assert widget.page.undo_delete() is False
    assert widget.page.undo_message(), "过期了却什么都不说"

    assert [frame["operation"] for frame in _mutate_frames(store)] == ["forget"]
    _assert_in_bin(widget, "mem:1", _entry()["text"])


def test_restoring_by_hand_drops_the_pending_undo():
    """用户自己在那一行点了「恢复」：反悔行必须跟着收掉（不然它是个过期的按钮）。"""
    clock = _Clock()
    widget = _widget(_FakeMemoryStore([_entry()]), clock=clock)
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)
    assert "· 撤销" in _bar(widget)

    _assert_in_bin(widget, "mem:1", _entry()["text"]).click()
    _wait(widget)

    _assert_active(widget, "mem:1", _entry()["text"])
    assert widget.undo_bar.isHidden(), (
        f"已经手动恢复了，反悔行还挂着：{widget.undo_bar.text()}")
    assert widget.page.pending_undo() is None


def test_the_expired_bar_never_vanishes_without_saying_where_the_row_went():
    """时间到了、定时器那一拍还没轮到（页面被别的事重画）：说明不许无声消失。"""
    clock = _Clock()
    widget = _widget(_FakeMemoryStore([_entry()]), clock=clock)
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)

    clock.advance(11.0)
    widget.search.setText("pytest")      # 一次与撤销无关的重画

    assert not widget.undo_bar.isHidden(), "时间过了，那条说明却无声消失了"
    assert "撤销时间已过" in widget.undo_bar.text(), widget.undo_bar.text()
    assert "回收站" in widget.undo_bar.text(), widget.undo_bar.text()
    assert widget.undo_button.isHidden()


def test_undo_after_the_row_was_restored_elsewhere_says_it_is_not_needed():
    clock = _Clock()
    store = _FakeMemoryStore([_entry()])
    widget = _widget(store, clock=clock)
    _action_button(widget.rows_list, "mem:1").click()
    _wait(widget)

    store.entries["mem:1"]["status"] = "active"
    store.entries["mem:1"]["revision"] = 7
    widget.reload()
    _wait(widget)

    assert widget.page.undo_delete() is False
    text = widget.page.undo_message()
    assert "这次撤销不用了" in text, text
    assert "有效状态" in text, text
    assert [frame["operation"] for frame in _mutate_frames(store)] == ["forget"], (
        "已经是有效状态了还发一次 restore 帧")
