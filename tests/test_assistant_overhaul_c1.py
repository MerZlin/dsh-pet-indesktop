# -*- coding: utf-8 -*-
"""UI 专项 C1：常驻侧栏、会话动作、正文搜索与早页回跳。"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QFontMetrics  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QListWidgetItem,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pet.assistant import chrome as chrome_mod  # noqa: E402
from pet.assistant import harness_history_ui, harness_sessions  # noqa: E402
from pet.assistant import reveal as reveal_mod  # noqa: E402
from pet.assistant import search_ui  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import sidebar as sidebar_mod  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.session_store import SessionMeta  # noqa: E402
from pet.harness_client.projection import durable_from_envelope  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _seed_sessions,
    app,
)
from tests.test_assistant_standing_sidebar import _near, _pixel_diff  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore")


def _show(panel, width=940, height=680):
    panel.resize(width, height)
    panel.show()
    _pump_deferred()
    return panel


def _pump(ms=80):
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _wait_until(predicate, budget=3.0):
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    app.processEvents()
    return bool(predicate())


# ---------------------------------------------------------------- 侧栏同前缀
SAME_PREFIX_TITLES = [
    "项目阶段评审意见整理与截止时间核对",
    "项目阶段评审意见整理与发布清单",
    "项目阶段评审意见整理与补充记录",
]


def test_same_prefix_rows_show_distinguishing_tails_and_keep_full_title(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _seed_sessions(_cfg, [(title, title) for title in SAME_PREFIX_TITLES])
        _show(panel, 860, 580)
        panel.refresh_sessions()
        _pump_deferred()

        lst = panel.session_list
        delegate = lst.itemDelegate()
        rows = [row for row in range(lst.count())
                if lst.item(row).text() in SAME_PREFIX_TITLES]
        assert len(rows) == len(SAME_PREFIX_TITLES)

        labels_by_title = {
            str(lst.item(row).text()): delegate.row_title_text(lst, row) for row in rows}
        labels = [labels_by_title[title] for title in SAME_PREFIX_TITLES]
        assert len(set(labels)) == len(labels), f"同前缀行仍然显示成同一串：{labels}"
        for row, title in zip(rows, [lst.item(row).text() for row in rows]):
            label = labels_by_title[title]
            assert title[-2:] in label, (label, title)
            assert label != title, "窄侧栏下应省略共同前缀，而不是整串照搬"
            item = lst.item(row)
            assert title in item.toolTip(), item.toolTip()
            assert item.data(Qt.ItemDataRole.AccessibleTextRole) == title

        # 聚焦其中一行：可访问文本/提示仍是完整原文，显示标签仍彼此区分。
        lst.setFocus(Qt.FocusReason.TabFocusReason)
        lst.setCurrentRow(rows[0])
        app.processEvents()
        assert lst.hasFocus()
        focused = [delegate.row_title_text(lst, row) for row in rows]
        assert len(set(focused)) == len(focused) == 3
        current_title = str(lst.item(rows[0]).text())
        assert current_title in lst.item(rows[0]).toolTip()
        assert lst.item(rows[0]).data(Qt.ItemDataRole.AccessibleTextRole) == current_title
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_session_list_paints_a_focus_ring_distinct_from_hover(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _seed_sessions(_cfg, [("第一条会话", "第一条"), ("第二条会话", "第二条")])
        _show(panel, 940, 680)
        panel.refresh_sessions()
        _pump_deferred()
        panel.activateWindow()
        app.processEvents()

        lst = panel.session_list
        lst.setCurrentRow(next(i for i in range(lst.count())
                               if lst.item(i).flags() & Qt.ItemFlag.ItemIsSelectable))
        panel.session_search.setFocus(Qt.FocusReason.OtherFocusReason)
        app.processEvents()
        assert not lst.hasFocus()
        plain = lst.viewport().grab()

        lst.setFocus(Qt.FocusReason.TabFocusReason)
        app.processEvents()
        assert lst.hasFocus(), "焦点没有落到会话列表"
        focused = lst.viewport().grab()
        diff = _pixel_diff(plain, focused)
        assert diff > 80, f"会话列表聚焦前后只有 {diff} 像素不同：没有焦点环"

    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 组头真实路径
def test_group_headers_disambiguate_identical_parent_names_and_carry_real_path():
    base = Path("C:/work")
    ws_a = str(base / "alpha" / "shared" / "app")
    ws_b = str(base / "beta" / "shared" / "app")
    metas = [
        SessionMeta("s1", "assistant", "2026-12-15T01:00:00Z", "2026-12-15T01:00:00Z",
                    preview="a", workspace=ws_a),
        SessionMeta("s2", "assistant", "2026-12-15T01:00:00Z", "2026-12-15T01:00:00Z",
                    preview="b", workspace=ws_b),
    ]
    groups = sidebar_mod.group_sessions_for_rail(metas)
    names = [name for name, _members in groups]
    assert len(set(names)) == 2, f"同父目录同名工作区组头仍然撞名：{names}"
    assert all("shared/app" in name for name in names)

    sidebar = sidebar_mod.AssistantSidebar()
    try:
        header = QListWidgetItem(names[0])
        header.setData(chrome_mod.GROUP_ROLE, names[0])
        header.setData(chrome_mod.GROUP_PATH_ROLE, ws_a)
        header.setFlags(Qt.ItemFlag.NoItemFlags)
        sidebar.session_list.addItem(header)
        app.processEvents()
        assert ws_a in header.toolTip(), "组头提示没有带真实路径"
        accessible = str(header.data(Qt.ItemDataRole.AccessibleTextRole) or "")
        assert ws_a in accessible, ("组头可访问文本没有带真实路径", accessible)

        seen: list[str] = []
        sidebar.workspace_group_activated.connect(seen.append)
        sidebar.show()
        _pump_deferred()
        QTest.mouseClick(sidebar.session_list.viewport(), Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier,
                         sidebar.session_list.visualItemRect(header).center())
        app.processEvents()
        assert seen == [ws_a], "点组头必须发出成员身上的真实路径"

        bare = QListWidgetItem("其他对话")
        bare.setData(chrome_mod.GROUP_ROLE, "其他对话")
        bare.setFlags(Qt.ItemFlag.NoItemFlags)
        sidebar.session_list.addItem(bare)
        _pump_deferred()
        seen.clear()
        QTest.mouseClick(sidebar.session_list.viewport(), Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier,
                         sidebar.session_list.visualItemRect(bare).center())
        app.processEvents()
        assert seen == [], "没有真实路径的组头不许切换"
        assert not str(bare.toolTip() or "").strip()
    finally:
        sidebar.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 会话动作
def test_session_row_actions_are_separate_24px_targets_and_confirm_before_delete(tmp_path):
    rect = QRectF(0.0, 0.0, 180.0, 34.0)
    actions = chrome_mod.rail_row_actions(rect, busy=False)
    assert [kind for kind, _box in actions] == [
        chrome_mod.ACTION_MENU, chrome_mod.ACTION_DELETE]
    boxes = [box for _kind, box in actions]
    for box in boxes:
        assert box.width() >= 24 and box.height() >= 24, (
            f"行内动作命中框小于 24px：{box.width()}×{box.height()}")
        assert rect.contains(box), box
    assert not boxes[0].intersects(boxes[1]), "删除与更多两个命中框不许重叠"
    assert boxes[0].center() != boxes[1].center()

    panel, _service, cfg = _panel(tmp_path)
    try:
        (session_id,) = _seed_sessions(cfg, [("要删的会话", "要删")])
        _show(panel, 940, 680)
        panel.refresh_sessions()
        _pump_deferred()
        lst = panel.session_list
        row = panel._row_of_session(session_id)
        assert row >= 0
        item_rect = lst.visualItemRect(lst.item(row))
        menu_calls: list[str] = []
        original_menu = panel._open_session_menu
        panel._open_session_menu = lambda sid, _pos: menu_calls.append(sid)
        try:
            menu_box = [box for kind, box in chrome_mod.rail_row_actions(item_rect, busy=False)
                        if kind == chrome_mod.ACTION_MENU][0]
            delete_box = [box for kind, box in chrome_mod.rail_row_actions(item_rect, busy=False)
                          if kind == chrome_mod.ACTION_DELETE][0]
            viewport = lst.viewport()
            QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=menu_box.center().toPoint())
            _pump_deferred()
            assert menu_calls == [session_id], "更多键没有打开对应会话菜单"
            assert panel.session_delete_confirm.isVisible() is False

            QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=delete_box.center().toPoint())
            _pump_deferred()
            assert panel.session_delete_confirm.isVisible() is True, "删除没有走页内确认"
            assert asst_session.has_session_file(cfg, session_id), "确认前一个字节都不许删"
            panel.session_delete_confirm.cancel_button.click()
            _pump_deferred()
            assert asst_session.has_session_file(cfg, session_id)
        finally:
            panel._open_session_menu = original_menu
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 正文搜索
class _GatedSearcher:
    def __init__(self):
        self.respects_cancel = False
        self.seen: list[str] = []
        self.gates: dict[str, object] = {}
        self.cancelled: list[str] = []
        import threading

        self._threading = threading

    def gate(self, query):
        import threading

        gate = self.gates.get(query)
        if gate is None:
            gate = threading.Event()
            self.gates[query] = gate
        return gate

    def search(self, query, *, limit=None, cancel=None, on_message=None, cursor=""):
        from pet.assistant import session_search as ss

        query = str(query)
        self.seen.append(query)
        gate = self.gate(query)
        gate.wait(5.0)
        if self.respects_cancel and cancel is not None and cancel.is_set():
            self.cancelled.append(query)
            raise ss.SearchCancelled("取消了")
        hit = ss.SearchHit(
            session_id=f"s-{query}", character_id="assistant-x",
            session_title=f"会话-{query}", session_preview="", session_created_at="",
            session_updated_at="", session_pinned=False,
            message_id=f"m-{query}-{cursor}", role="assistant",
            message_at="", message_index=0, snippet=f"片段-{query}-{cursor}",
            coverage=1.0, occurrences=1, exact_phrase=True, clipped=False)
        return ss.SearchReport(
            query=query, terms=(query,), hits=(hit,), scanned_sessions=1,
            scanned_messages=1, skipped_sessions=0, total_matches=1,
            truncated_results=False, truncated_scan=False, truncated_query=False,
            reason="", elapsed_ms=1.0, cache_hits=0, cache_misses=1)


def test_retyping_during_debounce_invalidates_the_inflight_query_immediately():
    searcher = _GatedSearcher()
    controller = search_ui.SessionSearchController(
        lambda: searcher, debounce_ms=1000)
    ready: list[object] = []
    failed: list[str] = []
    controller.ready.connect(ready.append)
    controller.failed.connect(failed.append)
    try:
        assert controller.run_now("旧查询") is True
        assert _wait_until(lambda: "旧查询" in searcher.seen)

        # 用户继续打字：还在去抖窗口里，但旧查询已经不再属于当前输入。
        controller.query("新查询")
        searcher.gate("旧查询").set()
        _pump(120)
        assert ready == [], f"旧查询在去抖期间回屏，串到了新关键词：{[r.query for r in ready]}"
        assert failed == []

        controller.run_now("新查询")
        assert _wait_until(lambda: "新查询" in searcher.seen)
        searcher.gate("新查询").set()
        assert _wait_until(lambda: len(ready) == 1)
        assert ready[0].query == "新查询"
        assert len(ready) == 1, "旧查询的迟到报告仍然被发布"
    finally:
        controller.shutdown()


def test_late_more_page_result_cannot_land_in_a_newer_query():
    searcher = _GatedSearcher()
    controller = search_ui.SessionSearchController(
        lambda: searcher, debounce_ms=1000)
    ready: list[object] = []
    controller.ready.connect(ready.append)
    try:
        assert controller.run_now("旧查询", cursor="fp:20") is True
        assert _wait_until(lambda: "旧查询" in searcher.seen)
        controller.query("新查询")
        searcher.gate("旧查询").set()
        _pump(80)
        assert ready == [], "续页迟到结果串进了新的查询"
        controller.run_now("新查询")
        assert _wait_until(lambda: "新查询" in searcher.seen)
        searcher.gate("新查询").set()
        assert _wait_until(lambda: len(ready) == 1)
        assert ready[0].query == "新查询" and ready[0].hits[0].message_id == "m-新查询-"
    finally:
        controller.shutdown()


def test_search_result_rows_keep_plain_text_and_carry_accessible_names():
    from pet.assistant import session_search as ss

    hit = ss.SearchHit(
        session_id="s-1", character_id="c", session_title="<b>原始标题</b>",
        session_preview="", session_created_at="", session_updated_at="",
        session_pinned=False, message_id="m-1", role="assistant",
        message_at="", message_index=0, snippet="片段 <tag>", coverage=1.0,
        occurrences=1, exact_phrase=True, clipped=False)
    report = ss.SearchReport(
        query="标题", terms=("标题",), hits=(hit,), scanned_sessions=1,
        scanned_messages=1, skipped_sessions=0, total_matches=1,
        truncated_results=False, truncated_scan=False, truncated_query=False,
        reason="", elapsed_ms=1.0, cache_hits=0, cache_misses=1)
    widget = search_ui.SessionSearchResults()
    try:
        widget.apply_report(report)
        row = widget._rows[0]
        assert row.title_label.textFormat() == Qt.TextFormat.PlainText
        assert row.title_label.text() == "<b>原始标题</b>"
        assert "<b>原始标题</b>" in row.accessibleName()
        assert row.meta_label.textFormat() == Qt.TextFormat.PlainText
        assert row.snippet_label.text() == "片段 <tag>"
    finally:
        widget.deleteLater()


# ---------------------------------------------------------------- 早页命中/回跳
def _scroll_area(rows=40, row_height=120, viewport_height=300):
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    body = QWidget()
    layout = QVBoxLayout(body)
    layout.setSpacing(0)
    widgets = []
    for _ in range(rows):
        row = QWidget()
        row.setFixedHeight(row_height)
        layout.addWidget(row)
        widgets.append(row)
    layout.addStretch(1)
    scroll.setWidget(body)
    scroll.resize(400, viewport_height)
    scroll.show()
    _pump(20)
    return scroll, widgets


def _offset(scroll, widget):
    return widget.mapTo(scroll.viewport(), QPoint(0, 0))


def _in_viewport(scroll, widget):
    viewport = scroll.viewport()
    if viewport is None or viewport.height() <= 0:
        return False
    return viewport.rect().intersects(QRect(_offset(scroll, widget), widget.rect().size()))


def test_reveal_follows_a_second_layout_without_range_change():
    scroll, rows = _scroll_area()
    try:
        reveal = reveal_mod.MessageReveal(scroll)
        reveal.reveal(rows, 5)
        _pump(80)
        assert _in_viewport(scroll, rows[5])
        bar = scroll.verticalScrollBar()
        maximum = bar.maximum()
        assert maximum > 0

        # 上方行变矮、末尾行等量变高：总高度与滚动范围不变，但目标被顶出视口。
        changed: list[tuple[int, int]] = []
        bar.rangeChanged.connect(lambda lo, hi: changed.append((lo, hi)))
        try:
            for row in rows[:5]:
                row.setFixedHeight(20)
            rows[-1].setFixedHeight(120 + 5 * 100)
            scroll.widget().layout().activate()
            app.processEvents()
            assert bar.maximum() == maximum, "这条用例需要二次布局不改变 range"
            assert changed == [], "二次布局不应触发 rangeChanged"
        finally:
            pass

        _pump(160)
        assert _in_viewport(scroll, rows[5]), (
            "二次布局没有触发 rangeChanged，命中项掉出视口后没人纠正："
            f"y={_offset(scroll, rows[5]).y()}")
    finally:
        scroll.close()


def test_reveal_by_harness_message_id_scrolls_the_matching_bubble():
    scroll, rows = _scroll_area()
    try:
        for index, row in enumerate(rows):
            row.setProperty("harnessMessageId", f"event-{index}")
        reveal = reveal_mod.MessageReveal(scroll)
        reveal.reveal(rows, "event-15")
        _pump(80)
        assert _in_viewport(scroll, rows[15]), _offset(scroll, rows[15]).y()
        assert not _in_viewport(scroll, rows[0])
    finally:
        scroll.close()


def test_reveal_drops_a_destroyed_target_quietly_and_keeps_working():
    scroll, rows = _scroll_area()
    try:
        reveal = reveal_mod.MessageReveal(scroll)
        reveal.reveal(rows, 5)
        _pump(40)
        rows[5].deleteLater()
        _pump(60)
        for row in rows[:5]:
            row.setFixedHeight(20)
        _pump(80)
        reveal.reveal(rows[10:], 0)
        _pump(80)
        assert _in_viewport(scroll, rows[10])
    finally:
        scroll.close()


# ---------------------------------------------------------------- 早页历史锚点
def _history_event(identity, sequence, *, category, payload, turn_id):
    return durable_from_envelope({
        "eventId": f"{identity.session_id}/{identity.branch_id}/{sequence}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": {
            "profileId": identity.profile_id,
            "backendId": identity.backend_id,
            "sessionId": identity.session_id,
            "branchId": identity.branch_id,
            "turnId": turn_id,
        },
        "sequence": int(sequence),
        "watermark": {"stage": "published"},
        "recordedAt": "2026-12-14T00:00:00Z",
        "payload": dict(payload),
    })


def _history_fixture(tmp_path, monkeypatch):
    from tests.test_assistant_budget_history_ack import _HistoryClient, _HistoryProjection
    from tests.test_assistant_fail_closed_dispatch import _harness_panel, _plan_lane

    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, _service, _cfg = _harness_panel(tmp_path)
    lane, assistant = _plan_lane(panel, tmp_path)
    identity = assistant.identity(panel._current_session_id())
    events = []
    for turn in range(1, 6):
        events.append(_history_event(
            identity, turn * 2 - 1, category="user_intent",
            payload={"text": f"第 {turn} 轮的问题"}, turn_id=f"turn:{turn}"))
        events.append(_history_event(
            identity, turn * 2, category="model_message",
            payload={"blocks": [{"kind": "text",
                                 "text": f"第 {turn} 轮的回答。" + "内容" * 80}]},
            turn_id=f"turn:{turn}"))
    client = _HistoryClient(tuple(events), len(events))
    floor = _HistoryProjection.history_revision[1]
    return panel, lane, assistant, client, identity, floor


def test_early_page_merge_keeps_the_visible_anchor_and_pixel_offset(tmp_path, monkeypatch):
    monkeypatch.setattr(harness_sessions, "RECENT_HISTORY_EVENTS", 6)
    monkeypatch.setattr(harness_sessions, "OLDER_HISTORY_EVENTS", 64)
    panel, lane, _assistant, client, identity, floor = _history_fixture(tmp_path, monkeypatch)
    _show(panel, 860, 580)
    try:
        page = harness_sessions.refresh_transcript(client, identity, floor)
        assert [event.sequence for event in page.events] == [5, 6, 7, 8, 9, 10]
        pager = lane._history_surface()
        assert pager.start(page) is True
        lane.accept_history_page(page)
        _pump_deferred()
        bar = panel.conversation.verticalScrollBar()
        bar.setValue(bar.minimum())
        _pump_deferred()
        viewport = panel.conversation.viewport()
        anchor = next((w for w in panel._bubbles
                       if w.mapTo(viewport, QPoint(0, w.height())).y() > 0), None)
        assert anchor is not None
        offset = anchor.mapTo(viewport, QPoint()).y()
        before_count = len(panel._bubbles)
        old_turn_id = anchor.property("harnessMessageId")

        older_events, older_turns = harness_sessions.older_transcript(
            client, identity, pager.events, root="")
        assert [event.sequence for event in older_events] == [1, 2, 3, 4]
        generation = (pager.generation, client.projection(identity).history_revision)
        pager._apply(generation, older_events, older_turns, "")
        _pump(120)

        assert len(panel._bubbles) > before_count, "早页没有合并进列表"
        assert old_turn_id is not None
        replacement = next(b for b in panel._bubbles
                           if b.property("harnessMessageId") == old_turn_id)
        restored = replacement.mapTo(viewport, QPoint()).y()
        assert abs(restored - offset) <= 2, (
            f"早页合并后锚点像素偏移变了：{offset} -> {restored}")
    finally:
        from pet.assistant import harness_lane as lane_mod

        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 目标已删/改名
def _long_session_with_mark(cfg, *, title, mark="验收标记词"):
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.custom_title = title
    session.messages = [
        ChatMessage("user" if index % 2 == 0 else "assistant",
                    (f"只有这里出现：{mark}。" if index == 5
                     else f"第 {index} 条填充对话，用于撑开长会话。"),
                    message_id=f"m{index}")
        for index in range(40)
    ]
    store.save(session)
    store.flush()
    return session.session_id


def test_search_hit_in_an_early_message_opens_and_stays_in_viewport(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        session_id = _long_session_with_mark(cfg, title="早页命中")
        _show(panel, 940, 680)
        panel.refresh_sessions()
        _pump_deferred()

        panel.session_search.setText("验收标记词")
        results = panel.search_results()
        assert _wait_until(lambda: results.row_count() == 1), results.head_text()
        hit = panel.search_report().hits[0]
        assert hit.session_id == session_id and hit.message_index == 5
        assert results.activate_row(0) is True
        assert _wait_until(lambda: panel.current_session_id() == session_id)
        _pump(160)

        viewport = panel.conversation.viewport()
        target = panel._bubbles[5]
        top_left = target.mapTo(viewport, QPoint(0, 0))
        assert viewport.rect().intersects(QRect(top_left, target.rect().size())), top_left
        assert not viewport.rect().intersects(QRect(
            panel._bubbles[-1].mapTo(viewport, QPoint(0, 0)),
            panel._bubbles[-1].rect().size())), "定位没有离开底部"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_deleted_search_target_shows_recovery_and_never_opens_a_near_title(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        target = _long_session_with_mark(cfg, title="将被删除")
        near = _long_session_with_mark(cfg, title="将被删除（同名近似）", mark="别的字")
        _show(panel, 940, 680)
        panel.refresh_sessions()
        _pump_deferred()
        panel.sidebar.show_library()
        panel.session_search.setText("验收标记词")
        results = panel.search_results()
        assert _wait_until(lambda: results.row_count() == 1)

        # 走真实删除路径（页内确认条）
        assert panel.delete_session(target) is False
        assert panel.session_delete_confirm.isVisible() is True
        panel.session_delete_confirm.confirm_button.click()
        _pump_deferred()
        assert not asst_session.has_session_file(cfg, target)

        opened: list[str] = []
        original_select = panel.select_session
        panel.select_session = lambda sid: (opened.append(sid), original_select(sid))[1]
        try:
            assert results.activate_row(0) is False, "目标删除后不许打开近似会话"
        finally:
            panel.select_session = original_select
        assert opened in ([], [target]), opened
        assert panel.current_session_id() != near
        assert panel.current_session_id() != target
        assert "删除" in results.note_label.text()
        actions = results.recovery_actions()
        assert "research" in actions and "open_session" in actions
        assert actions["open_session"].isVisible()
        for button in actions.values():
            assert button.width() >= button.sizeHint().width(), (
                f"窄侧栏把恢复按钮文字裁掉了：{button.text()} "
                f"{button.width()} < {button.sizeHint().width()}")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_renamed_session_keeps_identity_for_sidebar_and_old_search_hit(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        cfg.set("assistant_harness_engine", "off")
        session_id = _long_session_with_mark(cfg, title="评审意见整理与旧标题")
        _show(panel, 940, 680)
        panel.refresh_sessions()
        panel.session_search.setText("验收标记词")
        results = panel.search_results()
        assert _wait_until(lambda: results.row_count() == 1)
        hit_session = results.row_session_ids()[0]
        assert hit_session == session_id

        new_title = "评审意见整理与验收标记词"
        assert panel.rename_session(session_id, new_title) is True
        _pump_deferred()
        row = panel._row_of_session(session_id)
        assert row >= 0
        item = panel.session_list.item(row)
        assert item.text() == new_title
        assert new_title in item.toolTip()
        assert item.data(Qt.ItemDataRole.AccessibleTextRole) == new_title

        # 旧搜索命中的身份是会话 id，不随标题改名失效。
        assert results.activate_row(0) is True
        assert panel.current_session_id() == session_id
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
