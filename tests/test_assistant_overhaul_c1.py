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
from pet.assistant import session as asst_session  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.session_store import SessionMeta  # noqa: E402
from pet.harness_client.projection import durable_from_envelope  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _seed_sessions, app  # noqa: E402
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
