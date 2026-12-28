# -*- coding: utf-8 -*-
"""D12 接线：会话**全文**检索真正接到用户入口（历史页的搜索框）。

内核（`pet/assistant/session_search.py`）上一批已经交付，但它对界面零引用——
`panel.session_query()` 只过滤标题与 sidecar 的 `preview`，搜不到正文；用户记得的
是一句话，不是它落在哪条会话里。本文件盯的是**接线**，不是内核：

1. **能搜到正文**：命中落在没人写进标题/首条消息的那句话上（旧过滤器根本看不见它），
   结果行带会话标题、时间、角色、命中片段；
2. **点得开**：点一条结果真的切到那条会话（`current_session_id()` 核对，不靠"调用
   没抛异常"当证据）；
3. **不阻塞**：查询在 worker 线程上跑——用假 searcher + 心跳定时器咬住"同步实现会
   把 GUI 按住"；
4. **取消与令牌**：连续输入 / 清空会取消旧查询，迟到结果按令牌丢弃，取消不发布
   半张结果表；
5. **坏路径都可见**：空查询、纯标点、超长查询、结果上限、搜索失败各有合理表现，
   面板不崩；
6. **无查询时会话列表照旧**：没有查询时照旧显示会话列表（单工作区也保留组头，空态、计数都在原地）。

**不改任何磁盘数据**：本文件里的用例只读会话库，`store.save()` 只用来造夹具。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane, harness_session, harness_sessions  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import session_search as ss  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred, _pump_until  # noqa: E402
from tests.test_harness_client_support import harness_binary, isolated, write_script  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 夹具
def _pump(ms: int = 30) -> None:
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _seed(cfg, rows) -> list[str]:
    """造会话并落盘：``rows`` 是 ``(自定义标题, [(role, content), ...])``。"""
    store = asst_session.store(cfg)
    ids = []
    for title, messages in rows:
        session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
        session.custom_title = title
        session.messages = [
            ChatMessage(role, text, message_id=f"m{index}-{session.session_id}")
            for index, (role, text) in enumerate(messages)
        ]
        store.save(session)
        ids.append(session.session_id)
    store.flush()
    return ids


#: 三条会话：**正文**（助手回复）里带的那句话是"番茄钟"，标题与首条用户消息里都没有。
BODY_ROWS = [
    ("归档笔记", [
        ("user", "把下载文件夹里的截图归档到图片"),
        ("assistant", "已经归档好了，18 张截图都在 图片/截图/2026-10 里。"),
    ]),
    ("周报", [
        ("user", "写个周报"),
        ("assistant", "本周把番茄钟功能的收尾做完了，还剩下通知文案。"),
    ]),
    ("读一份资料", [
        ("user", "读一下设计稿"),
        ("assistant", "设计稿读完了，主要是排版的间距问题。"),
    ]),
]


def _labels(panel) -> list[str]:
    return [panel.session_list.item(row).text() for row in range(panel.session_list.count())]


def _results(panel):
    return panel.search_results()


def _query_done(panel, query):
    panel.session_search.setText(query)
    assert _pump_until(lambda: panel.search_report() is not None
                       and panel.search_report().query == query, budget=10), (
        panel.search_results().head_text())
    return panel.search_report()


# ---------------------------------------------------------------- 3. 不阻塞 GUI
class _SlowSearcher:
    """假 searcher：给定耗时，记录线程名（用来证明它真的不在 GUI 线程上跑）。"""

    def __init__(self, delay_s: float = 0.30, hits: int = 1) -> None:
        self.delay_s = delay_s
        self.hits = hits
        self.threads: list[str] = []
        self.queries: list[str] = []

    def search(self, query, *, limit=None, cancel=None, on_message=None):
        self.threads.append(threading.current_thread().name)
        self.queries.append(str(query))
        deadline = time.time() + self.delay_s
        while time.time() < deadline:
            if cancel is not None and cancel.is_set():
                raise ss.SearchCancelled("取消了")
            time.sleep(0.005)
        if cancel is not None and cancel.is_set():
            raise ss.SearchCancelled("取消了")
        hit = ss.SearchHit(
            session_id="s-1", character_id="assistant-x", session_title="慢查询的会话",
            session_preview="预览", session_created_at="2026-10-01T00:00:00+00:00",
            session_updated_at="2026-10-01T00:00:00+00:00", session_pinned=False,
            message_id="m-1", role="assistant", message_at="2026-10-01T00:00:00+00:00",
            message_index=0, snippet=f"命中：{query}", coverage=1.0, occurrences=1,
            exact_phrase=True, clipped=False)
        return ss.SearchReport(
            query=str(query), terms=(str(query),), hits=(hit,) * self.hits,
            scanned_sessions=1, scanned_messages=1, skipped_sessions=0,
            total_matches=self.hits, truncated_results=False, truncated_scan=False,
            truncated_query=False, reason="", elapsed_ms=self.delay_s * 1000.0,
            cache_hits=0, cache_misses=1)


# ---------------------------------------------------------------- 4. 取消与令牌
class _GatedSearcher:
    """能"卡住某一次查询"的假 searcher：测取消与迟到结果都靠它。"""

    def __init__(self) -> None:
        self.gates: dict = {}
        self.cancelled: list[str] = []
        self.seen: list[str] = []
        self.respects_cancel = True

    def gate(self, query: str) -> threading.Event:
        return self.gates.setdefault(query, threading.Event())

    def search(self, query, *, limit=None, cancel=None, on_message=None):
        query = str(query)
        self.seen.append(query)
        gate = self.gate(query)
        while not gate.is_set():
            if self.respects_cancel and cancel is not None and cancel.is_set():
                self.cancelled.append(query)
                raise ss.SearchCancelled("取消了")
            time.sleep(0.005)
        if self.respects_cancel and cancel is not None and cancel.is_set():
            self.cancelled.append(query)
            raise ss.SearchCancelled("取消了")
        hit = ss.SearchHit(
            session_id=f"s-{query}", character_id="assistant-x",
            session_title=f"会话-{query}", session_preview="", session_created_at="",
            session_updated_at="", session_pinned=False, message_id="m", role="assistant",
            message_at="", message_index=0, snippet=f"片段-{query}", coverage=1.0,
            occurrences=1, exact_phrase=True, clipped=False)
        return ss.SearchReport(
            query=query, terms=(query,), hits=(hit,), scanned_sessions=1,
            scanned_messages=1, skipped_sessions=0, total_matches=1,
            truncated_results=False, truncated_scan=False, truncated_query=False,
            reason="", elapsed_ms=1.0, cache_hits=0, cache_misses=1)


def _source(path) -> str:
    return path.read_text(encoding="utf-8")


def test_harness_ownership_uses_engine_discovery_without_sidecar(tmp_path, monkeypatch):
    from types import SimpleNamespace

    cfg = Config(base=tmp_path)
    discovered = 'session:discovered'
    stale = 'session:stale'
    harness_sessions.note_session(cfg, stale, title='stale')
    monkeypatch.setattr(harness_sessions, 'note_discovered', lambda *args, **kwargs: None)
    monkeypatch.setattr(harness_lane, 'sessions_mod', harness_sessions)
    client = SimpleNamespace(list_all_sessions=lambda **kwargs: [SimpleNamespace(
        session_id=discovered, updated_at='', event_count=1, terminal_state='')])
    assistant = SimpleNamespace(available=lambda: True, client=lambda: client)
    lane = SimpleNamespace(panel=SimpleNamespace(config=cfg), assistant=lambda: assistant,
                           _run_off_gui=lambda work, name: work())
    assert not harness_sessions.is_known(cfg, discovered)
    assert harness_lane.HarnessLane.owns_session(lane, discovered)
    assert not harness_lane.HarnessLane.owns_session(lane, stale)


# ------------------------------------------- 失效命中的下一步（审计榜第 8 条，2026-12-05）
def _hit(**overrides):
    from pet.assistant.session_search import SearchHit

    values = dict(
        session_id="session:stale", character_id="c", session_title="周报",
        session_preview="写个周报", session_created_at="2026-12-01T10:00:00",
        session_updated_at="2026-12-01T10:00:00", session_pinned=False,
        message_id="event:gone", role="assistant",
        message_at="2026-12-01T10:00:00", message_index=3,
        snippet="本周把番茄钟功能的收尾做完了", coverage=1.0, occurrences=1,
        exact_phrase=False, clipped=False,
    )
    values.update(overrides)
    return SearchHit(**values)


def _report(hits, query="番茄钟"):
    from pet.assistant.session_search import SearchReport

    return SearchReport(
        query=query, terms=(query,), hits=tuple(hits), scanned_sessions=1,
        scanned_messages=len(hits), skipped_sessions=0, total_matches=len(hits),
        truncated_results=False, truncated_scan=False, truncated_query=False,
        reason="", elapsed_ms=1.0, cache_hits=0, cache_misses=0,
    )
