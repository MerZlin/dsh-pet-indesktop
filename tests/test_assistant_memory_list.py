# -*- coding: utf-8 -*-
"""记忆页的**列表行**（设置页重构 B5，规格 §4.1 / §4.3）。

这一页原来用两张 `QTableWidget`（主表 + 回收站表）：四列、隐藏表头、`ResizeToContents`，
外加三行只为了把格子里那枚按钮压平的 qss 补丁。规格 §4.1 把它换成列表行：

```
工作区里那版 README 说的是旧流程                    [删除]   ← 主行 14px，可双击就地改
这个工作区 · 工具观察到的 · 3月4日 12:20 · 待复核            ← 次行 12px INK_3
```

本文件钉住五件事（每一条都是"用户能看见"的那一层，不是实现细节）：

1. 一行的结构：主行正文 + 次行（作用域·来源·时间）+ 右侧动作，objectName 是测试的定位点
   （`memory-row-*` 取代 `ai-settings-memory-action-*`），而且这一页**一个表格都没有**；
2. 双击主行就变成输入框，提交走 `revise`（判据仍在 `MemoryPage.editable_reason`）；
   只读行（`readonly_reason` 非空）**没有**编辑入口，也没有动作按钮；
3. 回收站那一行的状态词写清"保留到 {date}，期间可恢复"，动作换成「恢复」；
4. 读不到时组 1 顶上一行说明 + 一枚真的会再读一次的「重试」，**上一批行不许清空**，
   空态文案不许出现（读不到 ≠ 没有）；
5. 「已删除 N 条」这一组在 N=0 时整组不出现；
6. 列表**首帧即终态**：第一次显示之后视口就容得下全部行、没有多余的那条滚动条，再排一次
   布局数值一个字都不变（`_sync_height` 那个缺陷：首屏只画一行 + 多一条滚动条）。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QTableWidget  # noqa: E402

from pet.assistant import settings_copy, theme  # noqa: E402
from pet.assistant.memory_list import MemoryList  # noqa: E402
from tests.test_assistant_memory_page_mutation import (  # noqa: E402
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


class _Flaky(_FakeMemoryStore):
    """会读不到的服务端：`fail_queries` 打开时每一次 `memory.query` 都抛（其余照旧）。"""

    def __init__(self, entries=None, **kwargs):
        super().__init__(entries, **kwargs)
        self.fail_queries = False
        self.query_count = 0

    def call(self, method, params=None):
        if method == "memory.query":
            self.query_count += 1
            if self.fail_queries:
                self.calls.append((method, dict(params or {})))
                raise RuntimeError("memory service is down")
        return super().call(method, params)


def _wait(widget, budget: float = 5.0):
    assert widget.wait_for_idle(budget), (
        f"记忆页后台任务没有收口（pending={widget.pending_text()!r}）")


def _widget(store):
    _qapp()
    from pet.assistant import memory_page

    widget = memory_page.MemoryWidget(memory_page.MemoryPage(store))
    _wait(widget)
    return widget


def _frames(store):
    return [params for method, params in store.calls if method == "memory.mutate"]


# ---------------------------------------------------------------------------
# 1. 行结构
# ---------------------------------------------------------------------------


def test_a_row_carries_the_text_the_scope_the_source_the_time_and_an_action():
    widget = _widget(_Flaky([_entry()]))
    assert isinstance(widget.rows_list, MemoryList)
    row = widget.rows_list.row_widget(0)
    assert row is not None, "一条记忆没有画成一行"
    # 定位点：`memory-row-<id>` / `memory-row-text-<id>` / …（规格 §4.1，替代表格那套）
    assert row.objectName() == "memory-row-mem:1"
    assert row.text_label.objectName() == "memory-row-text-mem:1"
    assert row.meta_label.objectName() == "memory-row-meta-mem:1"
    assert row.action_button is not None
    assert row.action_button.objectName() == "memory-row-action-mem:1"

    assert row.text_label.text() == "这个仓库用 pytest -q 就够"
    # 主行复用当前正文字号，次行复用辅助字号；不让宿主泛化规则把它压小。
    assert row.text_label.font().pixelSize() == theme.BODY_PX == 16
    assert row.meta_label.font().pixelSize() == theme.AUX_PX == 13

    meta = row.meta_label.text()
    assert "个人（跨项目）" in meta, meta
    assert "你说过" in meta, meta
    assert "月" in meta and "日" in meta, f"次行没有观察时间：{meta}"
    assert row.action_button.text() == settings_copy.MEMORY_ROW_DELETE

    # 这一页**一个表格都没有**（规格 §2.7 第 39 条：表格是"廉价感"的主要来源）
    assert widget.widget.findChildren(QTableWidget) == []


def test_two_rows_are_not_glued_together():
    """两行之间有一条 1px 发丝线：否则读起来像同一条记忆折了行。"""
    widget = _widget(_Flaky([_entry(), _entry("mem:2", text="报告先给结论")]))
    assert widget.rows_list.count() == 2
    assert len(widget.rows_list.separators) == 1
    assert widget.rows_list.separators[0].height() == 1


# ---------------------------------------------------------------------------
# 2. 双击就地改 / 只读行没有入口
# ---------------------------------------------------------------------------


def test_double_clicking_the_main_line_turns_it_into_an_input_and_commits_through_revise():
    store = _Flaky([_entry()])
    widget = _widget(store)
    widget.widget.show()
    try:
        row = widget.rows_list.row_widget(0)
        assert row.editable(), row._reason
        QTest.mouseDClick(row.text_label, Qt.MouseButton.LeftButton)
        assert row.editor is not None, "双击之后行内没有变成输入框"
        assert row.editor.isVisibleTo(widget.widget)
        assert not row.text_label.isVisibleTo(widget.widget), "输入框与正文同时露出来了"
        assert row.editor.text() == "这个仓库用 pytest -q 就够", "输入框里不是现在那一版正文"

        row.editor.setText("这个仓库用 pytest -q 就够（改过）")
        QTest.keyClick(row.editor, Qt.Key.Key_Return)
        _wait(widget)

        frames = _frames(store)
        assert len(frames) == 1, store.calls
        assert frames[0]["operation"] == "revise", frames
        assert frames[0]["entryId"] == "mem:1"
        assert frames[0]["expectedRevision"] == 2, "改的版本必须是我读到的那一版（CAS）"
        assert frames[0]["draft"]["text"] == "这个仓库用 pytest -q 就够（改过）"
        assert widget.rows_list.texts() == ["这个仓库用 pytest -q 就够（改过）"]
    finally:
        widget.widget.close()


def test_escape_abandons_the_edit_and_sends_nothing():
    store = _Flaky([_entry()])
    widget = _widget(store)
    widget.widget.show()
    try:
        row = widget.rows_list.row_widget(0)
        QTest.mouseDClick(row.text_label, Qt.MouseButton.LeftButton)
        row.editor.setText("不想要了")
        QTest.keyClick(row.editor, Qt.Key.Key_Escape)
        assert row.editor is None, "Esc 之后输入框还留着"
        assert row.text_label.isVisibleTo(widget.widget)
        assert _frames(store) == [], "Esc 只是撤这一次编辑，不该发帧"
    finally:
        widget.widget.close()


def test_a_read_only_row_has_no_edit_entry_and_no_action():
    """外部来源的行：没有动作按钮、没有编辑入口，但**必须**说清为什么（`只读` + 悬停）。"""
    store = _Flaky([_entry(origin="external_agent")])
    widget = _widget(store)
    widget.widget.show()
    try:
        page_row = widget.page.rows()[0]
        assert widget.page.readonly_reason(page_row), "判据层没说为什么只读"
        row = widget.rows_list.row_widget(0)
        assert row.action_button is None
        assert row.readonly_label is not None
        assert row.readonly_label.text() == settings_copy.MEMORY_ROW_READONLY
        assert "外部来源" in row.readonly_label.toolTip(), row.readonly_label.toolTip()

        assert not row.editable()
        QTest.mouseDClick(row.text_label, Qt.MouseButton.LeftButton)
        assert row.editor is None, "只读行居然能进编辑态"
        assert _frames(store) == []
    finally:
        widget.widget.close()


# ---------------------------------------------------------------------------
# 3. 回收站行
# ---------------------------------------------------------------------------


def test_a_recycled_row_says_how_long_it_stays_and_offers_restore():
    stamp = "2026-12-17T00:00:00.000Z"
    store = _Flaky([_entry(status="archived", retainUntil=stamp)])
    widget = _widget(store)
    assert widget.trash_list.count() == 1
    row = widget.trash_list.row_widget(0)
    meta = row.meta_label.text()
    assert "保留到 2026-12-17" in meta, meta
    assert "可恢复" in meta, meta
    # 与 `settings_copy` 是同一份字面量（不是页面里另写一遍）
    assert settings_copy.MEMORY_TRASH_STATUS.format(date="2026-12-17") in meta, meta
    assert row.action_button is not None
    assert row.action_button.text() == settings_copy.MEMORY_ROW_RESTORE
    assert row.action_button.objectName() == "memory-row-action-mem:1"


# ---------------------------------------------------------------------------
# 4. 读不到：说明 + 真的会重读的「重试」，上一批行不清空
# ---------------------------------------------------------------------------


def test_a_failed_read_keeps_the_previous_rows_and_the_retry_really_reads_again():
    store = _Flaky([_entry()])
    widget = _widget(store)
    assert widget.rows_list.count() == 1
    before = store.query_count

    store.fail_queries = True
    widget.reload()
    _wait(widget)
    assert widget.problem_row.isVisibleTo(widget.widget), "读不到却什么都没说"
    assert "记忆这会儿读不到" in widget.problem_label.text(), widget.problem_label.text()
    # 那句"这里不读旧版 memory.json…以这一页为准"只在读不到时出现
    assert "memory.json" in widget.problem_label.text(), widget.problem_label.text()
    assert widget.retry_button.text() == settings_copy.MEMORY_RETRY
    assert widget.retry_button.isVisibleTo(widget.widget)
    assert widget.rows_list.count() == 1, "读不到把上一批行清空了"

    failed_reads = store.query_count
    store.fail_queries = False
    widget.retry_button.click()
    _wait(widget)
    assert store.query_count > failed_reads, "「重试」按下去没有再读一次"
    assert not widget.problem_row.isVisibleTo(widget.widget), "读回来了说明还挂着"
    assert widget.rows_list.count() == 1
    assert before < store.query_count


def test_the_empty_state_stays_quiet_while_the_service_is_unreachable():
    store = _Flaky([])
    store.fail_queries = True
    widget = _widget(store)
    assert widget.rows_list.count() == 0
    assert widget.problem_row.isVisibleTo(widget.widget)
    assert not widget.empty_label.isVisibleTo(widget.widget), (
        "读不到的时候不许说「还没有记忆」——读不到 ≠ 没有")


# ---------------------------------------------------------------------------
# 5. N=0 时「已删除」整组不出现
# ---------------------------------------------------------------------------


def test_the_trash_group_is_absent_when_nothing_was_deleted():
    store = _Flaky([_entry()])
    widget = _widget(store)
    assert widget.trash_list.count() == 0
    assert not widget.trash_group.isVisibleTo(widget.widget), "N=0 时这一组还在屏上"

    widget.rows_list.action_button(0).click()
    _wait(widget)
    assert _frames(store)[0]["operation"] == "forget"
    assert widget.trash_group.isVisibleTo(widget.widget)
    assert widget.trash_group.title_label.text() == (
        settings_copy.MEMORY_GROUP_TRASH.replace("N", "1"))
    assert not widget.trash_group.detail_open(), "回收站默认收起（要先点开才看得见）"


# ---------------------------------------------------------------------------
# 6. 首帧即终态：列表第一次显示就该是最终形态
# ---------------------------------------------------------------------------


def _open_settings_memory(tmp_path, width, height):
    """在**真设置页**上打开「记忆」：进页之后只让事件循环走一遍，不做额外排布 / flush。"""
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_panel import _FakeService

    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    panel._config_link = lambda: HarnessConfigLink(lambda: FakeConnection())
    panel.resize(width, height)
    panel.show()
    panel.open_settings()
    panel.settings_host.select("memory")
    _qapp().processEvents()
    window = panel.settings_host.ai_window()
    if window is not None:
        _wait(window.memory_widget)
    return panel


def _list_geometry(rows_list):
    """(列表高, 视口高, 竖向滚动条 maximum, 最后一行下缘)——四个都是用户看得见的那几个数。"""
    return (rows_list.height(), rows_list.viewport().height(),
            rows_list.verticalScrollBar().maximum(),
            max(row.geometry().bottom() for row in rows_list.rows) + 1)


def test_the_memory_list_is_finished_on_the_first_frame(tmp_path):
    """首帧即终态：一次显示之后视口就容得下全部行、没有多余的那条滚动条。

    修的是 `memory_list.MemoryList._sync_height`：它在行还没按最终宽度排完时就把
    `maximumHeight` 焊死，真渲染里量到 `list_h 58 / 滚动条 maximum 39`（一屏只画出一行，
    还多一条本来不该出现的滚动条），要到下一轮布局（`grab()` 之后）才收敛成 `97 / 0`。

    所以判据是**两次数值逐项相等**：不是"第二次对了"，而是"第一次就是对的"。行数少的场景
    构造（一屏之内），因此"全部行都在视口里"与"竖向不需要滚动"同时成立。
    """
    panel = _open_settings_memory(tmp_path, 940, 680)
    try:
        rows_list = panel.settings_host.ai_window().memory_widget.rows_list
        assert rows_list.count() >= 2, "这一条要在多行场景上量"
        first = _list_geometry(rows_list)
        height, viewport_height, bar_maximum, rows_bottom = first
        assert rows_bottom <= viewport_height, (
            f"首帧视口里装不下全部行：最后一行下缘 {rows_bottom} > 视口 {viewport_height}")
        assert bar_maximum == 0, (
            f"首帧多出一条竖向滚动条（maximum {bar_maximum}）：列表 {height} 高、视口 {viewport_height}")

        panel.grab()
        _qapp().processEvents()
        again = _list_geometry(rows_list)
        assert again == first, f"再排一次布局数值就变了（首帧不是终态）：{first} → {again}"
    finally:
        panel.close()
        panel.deleteLater()
        _qapp().processEvents()
