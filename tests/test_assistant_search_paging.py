# -*- coding: utf-8 -*-
"""检索入口的三件事：回合定位、游标续读、「你的操作」留痕。

守的是内核终审指出的那一块：`recall` 能给模型的（关键词 → 命中带回合 + 片段 + 下一页
游标），用户自己也要能拿到。入口复用既有侧栏搜索框与它的结果区，不新造后端。

1. **续读**：第一页 20 条之外还有命中时，报告给出游标；第二、三页与第一页不重不漏，
   最后一页没有游标；拿别的查询的游标来续会当场拒绝（不拼两张表）；
2. **回合定位**：Harness 转录的命中带 1 起的回合序号，旧引擎会话没有这个概念（0）；
3. **无命中**：结果区明说"正文里没有命中"，不摆一张空表；
4. **留痕**：回车那一下在对话流里留一条 `StepBar(action_receipt=True)`——不是消息、
   不是工具调用（`tool_call_count() == 0`）。
"""

from __future__ import annotations

import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import session_search as ss  # noqa: E402
from pet.assistant.namespace import ASSISTANT_NAMESPACE  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_harness_body_search import _blob, _event  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])

BASE_TIME = "2026-10-01T00:00:00.000000+00:00"


# ---------------------------------------------------------------- 夹具
def _write_session(folder, session_id: str, texts) -> None:
    folder = os.fspath(folder)
    os.makedirs(folder, exist_ok=True)
    messages = [{
        "role": "user", "content": text,
        "created_at": f"2026-10-01T00:00:{index:02d}.000000+00:00",
        "message_id": f"{session_id}-m{index}",
    } for index, text in enumerate(texts)]
    payload = {
        "session_id": session_id, "character_id": ASSISTANT_NAMESPACE, "provider_id": "p",
        "system_prompt": "sys", "created_at": BASE_TIME, "updated_at": BASE_TIME,
        "title": "", "pinned": False, "messages": messages,
    }
    with open(os.path.join(folder, f"{session_id}.json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)


@pytest.fixture()
def searcher(tmp_path):
    folder = tmp_path / "sessions" / ASSISTANT_NAMESPACE
    _write_session(folder, "s-many", [f"苹果第 {index} 次" for index in range(45)])
    return ss.SessionSearcher([folder])


def _hit(**overrides):
    values = dict(
        session_id="s-one", character_id=ASSISTANT_NAMESPACE, session_title="标题",
        session_preview="正文", session_created_at=BASE_TIME, session_updated_at=BASE_TIME,
        session_pinned=False, message_id="m-1", role="assistant", message_at="",
        message_index=0, snippet="片段", coverage=1.0, occurrences=1,
        exact_phrase=True, clipped=False, turn=0,
    )
    values.update(overrides)
    return ss.SearchHit(**values)


def _report(*, hits=(), has_more=False, cursor="", total=None):
    return ss.SearchReport(
        query="番茄", terms=("番茄",), hits=tuple(hits), scanned_sessions=1,
        scanned_messages=len(hits), skipped_sessions=0,
        total_matches=total if total is not None else len(hits),
        truncated_results=has_more, truncated_scan=False, truncated_query=False,
        reason="", elapsed_ms=1.0, cache_hits=0, cache_misses=0,
        has_more=has_more, cursor=cursor,
    )


# ---------------------------------------------------------------- 1. 游标续读（内核）
def test_pages_continue_on_the_same_query_without_gaps_or_repeats(searcher):
    first = searcher.search("苹果", limit=20)

    assert len(first.hits) == 20
    assert first.total_matches == 45
    assert first.has_more is True and first.truncated_results is True
    assert first.cursor

    second = searcher.search("苹果", limit=20, cursor=first.cursor)
    third = searcher.search("苹果", limit=20, cursor=second.cursor)

    assert len(second.hits) == 20 and second.has_more is True
    assert len(third.hits) == 5 and third.has_more is False and third.cursor == ""

    seen = [hit.message_id for hit in (*first.hits, *second.hits, *third.hits)]
    assert len(seen) == len(set(seen)) == 45, "三页之间不许重复，也不许漏"


def test_a_cursor_from_another_query_is_refused(searcher):
    first = searcher.search("苹果", limit=5)

    with pytest.raises(ValueError):
        searcher.search("香蕉", limit=5, cursor=first.cursor)


# ---------------------------------------------------------------- 5. 留痕
class _FakeSearcher:
    def __init__(self, report):
        self.report = report
        self.calls = []

    def search(self, query, *, limit=None, cancel=None, on_message=None):
        self.calls.append((query, limit))
        return self.report


def _receipt_rows(panel):
    return [row for row in panel.findChildren(asst_cards.StepBar)
            if any("你的操作" in line for line in row.lines())]
