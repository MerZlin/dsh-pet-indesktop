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
6. **旧行为不变**：没有查询时会话列表一字未改（分组、空态、计数都在原地）。

**不改任何磁盘数据**：本文件里的用例只读会话库，`store.save()` 只用来造夹具。
"""

from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import search_ui  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import session_search as ss  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 夹具
def _pump(ms: int = 30) -> None:
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _panel(tmp_path):
    cfg = Config(base=tmp_path)
    service = _FakeService()
    panel = asst_panel.AssistantPanel(cfg, service=service)
    return panel, service, cfg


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


# ---------------------------------------------------------------- 1. 能搜到正文
def test_a_query_that_only_lives_in_message_bodies_is_found(tmp_path):
    """**这一条是整批的核心**：标题与首条用户消息都没有「番茄钟」，旧过滤器必然空表。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()

        # 旧过滤器（标题 + 首条用户消息）对这个查询一条都看不见
        assert panel.session_query() == ""
        panel.session_search.setText("番茄钟")
        assert _labels(panel) == [], "标题过滤必然空表——这正是要修的那个缺口"

        results = _results(panel)
        assert _pump_until(lambda: results.row_count() == 1), (
            f"正文命中没有出现：{results.row_texts()}")
        text = "\n".join(results.row_texts())
        assert "周报" in text, "结果行要带会话标题"
        assert "番茄钟" in text, "结果行要带命中片段"
        assert "助手" in text, "结果行要带角色"
        # 时间：相对时间（与侧轨同一种说法），空串说明没读到消息时刻
        assert any(word in text for word in ("刚刚", "分钟前", "小时前", "昨天", "-")), text
    finally:
        panel.close()
        _pump(60)


def test_chinese_and_case_insensitive_queries_both_work(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed(cfg, [
            ("Weekly Report", [("user", "随便看看"), ("assistant", "Quarterly-REPORT.pdf 已经归到文档")]),
            ("归档", [("user", "归档截图"), ("assistant", "都放好了")]),
        ])
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        results = _results(panel)

        panel.session_search.setText("quarterly-report")
        assert _pump_until(lambda: results.row_count() == 1), results.row_texts()
        assert "Weekly Report" in "\n".join(results.row_texts())

        panel.session_search.setText("归档")
        assert _pump_until(lambda: results.row_count() >= 1), results.row_texts()
    finally:
        panel.close()
        _pump(60)


def test_the_hit_row_carries_title_time_role_and_snippet_in_that_order(tmp_path):
    """一条结果行的三段：标题 / 「角色 · 时间」/ 片段（顺序即读法）。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        results = _results(panel)
        panel.session_search.setText("番茄钟")
        assert _pump_until(lambda: results.row_count() == 1)

        lines = results.row_texts()[0].splitlines()
        assert lines[0] == "周报"
        assert lines[1].startswith("助手 · "), lines[1]
        assert "番茄钟" in lines[2]
    finally:
        panel.close()
        _pump(60)


# ---------------------------------------------------------------- 2. 点得开
def test_clicking_a_hit_really_opens_that_session(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        results = _results(panel)
        panel.session_search.setText("番茄钟")
        assert _pump_until(lambda: results.row_count() == 1)

        assert results.activate_row(0) is True
        _pump(60)
        assert panel.current_session_id() == ids[1], "点结果必须真的切到那条会话"
        assert panel.current_page() == "conversation", "点完要回到对话页（与选会话同一条路径）"
    finally:
        panel.close()
        _pump(60)


def test_a_hit_on_a_missing_session_does_not_break_the_panel(tmp_path):
    """会话在搜索与点击之间被删掉：如实返回失败，面板不崩。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        ids = _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        before = panel.current_session_id()

        assert panel.open_search_hit("不存在的会话id", 0) is False
        _pump(30)
        assert panel.current_session_id() == before
        assert panel.search_results() is not None
        assert ids  # 夹具确实造了会话（本用例只验证坏 id 不被当成"打开了"）
    finally:
        panel.close()
        _pump(60)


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


def test_the_search_runs_off_the_gui_thread_and_the_event_loop_keeps_ticking(tmp_path):
    """**同步实现会在这里当场红**：心跳定时器一旦被搜索按住，ticks 就是 0。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        searcher = _SlowSearcher(delay_s=0.35)
        panel.set_session_searcher(searcher)
        panel.show()
        panel.open_history()

        ticks = {"count": 0, "gaps": []}
        heartbeat = QTimer(panel)
        heartbeat.setInterval(20)
        last = {"at": time.perf_counter()}

        def _beat() -> None:
            now = time.perf_counter()
            ticks["gaps"].append((now - last["at"]) * 1000.0)
            last["at"] = now
            ticks["count"] += 1

        heartbeat.timeout.connect(_beat)
        heartbeat.start()

        started = time.perf_counter()
        panel.session_search.setText("番茄钟")
        results = _results(panel)
        assert _pump_until(lambda: results.row_count() == 1, budget=5.0)
        elapsed = time.perf_counter() - started
        heartbeat.stop()

        assert elapsed >= 0.30, "假 searcher 确实慢（否则这条用例证明不了任何事）"
        assert ticks["count"] >= 8, (
            f"搜索期间事件循环只转了 {ticks['count']} 次——同步实现会把它按住")
        worst = max(ticks["gaps"]) if ticks["gaps"] else 0.0
        assert worst < 200.0, f"最长一次没跑事件循环 {worst:.0f}ms（GUI 被阻塞）"
        assert searcher.threads and all(
            name != threading.main_thread().name for name in searcher.threads
        ), f"查询跑在了 GUI 线程上：{searcher.threads}"
    finally:
        panel.close()
        _pump(120)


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


def test_typing_again_cancels_the_older_query_and_drops_its_late_result(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        searcher = _GatedSearcher()
        panel.set_session_searcher(searcher)
        panel.show()
        panel.open_history()
        results = _results(panel)

        panel.session_search.setText("第一个")
        assert _pump_until(lambda: "第一个" in searcher.seen), "第一条查询没进 worker"
        panel.session_search.setText("第二个")
        assert _pump_until(lambda: "第二个" in searcher.seen), "第二条查询没进 worker"

        # 放行**两条**：先到的那条属于旧令牌，必须被丢弃
        searcher.gate("第一个").set()
        searcher.gate("第二个").set()
        assert _pump_until(lambda: results.row_count() == 1)
        text = "\n".join(results.row_texts())
        assert "会话-第二个" in text, f"迟到结果覆盖了新结果：{text}"
        assert "会话-第一个" not in text
        assert "第一个" in searcher.cancelled, "旧查询要被取消，不能只是丢掉结果"
    finally:
        panel.close()
        _pump(120)


def test_a_worker_that_ignores_the_cancel_flag_is_still_dropped_by_token(tmp_path):
    """worker 慢到没看见取消标记（或压根不实现）：**令牌**必须兜住。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        searcher = _GatedSearcher()
        searcher.respects_cancel = False
        panel.set_session_searcher(searcher)
        panel.show()
        panel.open_history()
        results = _results(panel)

        panel.session_search.setText("旧查询")
        assert _pump_until(lambda: "旧查询" in searcher.seen)
        panel.session_search.setText("新查询")
        assert _pump_until(lambda: "新查询" in searcher.seen)

        searcher.gate("新查询").set()
        assert _pump_until(lambda: results.row_count() == 1)
        searcher.gate("旧查询").set()          # 旧查询现在才回来
        _pump(200)
        text = "\n".join(results.row_texts())
        assert "会话-新查询" in text
        assert "会话-旧查询" not in text, "迟到结果按令牌丢弃，不许覆盖屏幕"
    finally:
        panel.close()
        _pump(120)


def test_a_cancel_never_publishes_a_half_result_table(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        searcher = _GatedSearcher()
        panel.set_session_searcher(searcher)
        panel.show()
        panel.open_history()
        results = _results(panel)

        panel.session_search.setText("会被取消")
        assert _pump_until(lambda: "会被取消" in searcher.seen)
        panel.session_search.clear()           # 清空 = 取消
        searcher.gate("会被取消").set()
        _pump(250)

        assert results.row_count() == 0, "取消不发布任何部分结果"
        assert results.isHidden(), "清空搜索框之后结果区整块收起"
        assert "会被取消" in searcher.cancelled
    finally:
        panel.close()
        _pump(120)


# ---------------------------------------------------------------- 5. 坏路径可见
def test_an_empty_query_never_starts_a_search_and_hides_the_result_area(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        searcher = _GatedSearcher()
        panel.set_session_searcher(searcher)
        panel.show()
        panel.open_history()

        panel.session_search.setText("   ")
        _pump(150)
        assert searcher.seen == [], "纯空白不许发查询（连 worker 都不该起）"
        assert _results(panel).isHidden()
    finally:
        panel.close()
        _pump(60)


def test_punctuation_only_and_overlong_queries_have_visible_behaviour(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        results = _results(panel)

        panel.session_search.setText("？？？")
        assert _pump_until(
            lambda: results.head_text() in (search_ui.NO_HIT_TEXT,
                                            search_ui.NO_HIT_AT_ALL_TEXT)
        ), results.head_text()
        assert results.row_count() == 0
        assert results.head_text() == search_ui.NO_HIT_AT_ALL_TEXT, (
            "标题一条都没命中时，结论要同时说标题——只写『正文里没有命中』会让人以为"
            "标题被搜过")

        # 超长查询走控制器（输入框有 64 字上限，这里是内核的 200 字上限）
        controller = panel.search_controller()
        assert controller is not None
        controller.run_now("长" * (ss.MAX_QUERY_CHARS + 50))
        assert _pump_until(lambda: search_ui.TRUNCATED_QUERY_TEXT in results.note_text()), (
            results.note_text())
    finally:
        panel.close()
        _pump(120)


def test_the_result_cap_and_the_scan_cap_are_both_said_out_loud(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        results = _results(panel)

        # 先让控制器存在（一次普通查询），再点名撞上限
        panel.session_search.setText("的")
        assert _pump_until(lambda: results.row_count() >= 1), results.row_texts()
        controller = panel.search_controller()
        assert controller is not None

        controller.run_now("的", limit=1)
        assert _pump_until(lambda: "未列出" in results.note_text()), results.note_text()
        assert results.row_count() == 1, "上限就是上限：界面上只画一条"
        assert "未列出" in results.note_text(), "撞到条数上限要如实说，不许静默截断"
    finally:
        panel.close()
        _pump(120)


def test_a_broken_search_shows_one_readable_line_and_the_panel_survives(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        class _Broken:
            def search(self, query, **_kwargs):
                raise RuntimeError("索引坏了")

        panel.set_session_searcher(_Broken())
        panel.show()
        panel.open_history()
        results = _results(panel)
        panel.session_search.setText("随便")
        assert _pump_until(
            lambda: results.head_text().startswith(search_ui.ERROR_PREFIX)), results.head_text()
        assert "RuntimeError" in results.head_text(), "失败要说清是什么错，不许只说『出错了』"
        assert panel.search_results() is not None
        # 面板还能继续用：换成能搜的 searcher，下一次查询照常出结果
        panel.set_session_searcher(_GatedSearcher())
        searcher = panel._session_searcher
        panel.session_search.setText("恢复")
        assert _pump_until(lambda: "恢复" in searcher.seen)
        searcher.gate("恢复").set()
        assert _pump_until(lambda: results.row_count() == 1)
    finally:
        panel.close()
        _pump(120)


# ---------------------------------------------------------------- 6. 旧行为不变
def test_without_a_query_the_session_list_is_exactly_as_before(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()

        assert _results(panel).isHidden(), "没有查询时结果区整块收起（不占位）"
        assert len(_labels(panel)) == 3
        assert panel.recent_label.isHidden(), "没有搜索时不显示计数"
        assert panel.rail_empty.isHidden()
        assert panel.session_search.text() == ""
        assert panel.search_controller() is None or panel.search_controller().is_busy() is False

        # 清空之后回到同一屏
        panel.session_search.setText("番茄钟")
        assert _pump_until(lambda: _results(panel).row_count() == 1)
        panel.session_search.clear()
        _pump(120)
        assert _results(panel).isHidden()
        assert len(_labels(panel)) == 3
    finally:
        panel.close()
        _pump(60)


# ---------------------------------------------------------------- 7. 静态钉子
def test_no_search_worker_survives_a_settled_query(tmp_path):
    """一次查询用的线程**用完即弃**：结果到了之后一条 `assistant-search*` 都不许剩。

    这是"不得新增常驻线程"的机器证据：worker 是短命的 daemon，不是线程池、不是轮询。
    """
    panel, _service, cfg = _panel(tmp_path)
    try:
        _seed(cfg, BODY_ROWS)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        results = _results(panel)
        panel.session_search.setText("番茄钟")
        assert _pump_until(lambda: results.row_count() == 1)

        def _leftovers() -> list[str]:
            return [thread.name for thread in threading.enumerate()
                    if thread.name.startswith("assistant-search")]

        assert _pump_until(lambda: not _leftovers(), budget=5.0), _leftovers()
        assert panel.search_controller().is_busy() is False
    finally:
        panel.close()
        _pump(120)


def _source(path) -> str:
    return path.read_text(encoding="utf-8")


def test_the_wiring_module_adds_no_preference_keys_and_no_polling_timer():
    """没有新偏好键、没有常驻轮询：去抖是**一次性**定时器，查询是短命 worker。"""
    import ast
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "pet" / "assistant" / "search_ui.py"
    text = _source(path)
    assert "config.set(" not in text and "persisted_set(" not in text, (
        "检索接线不许新增偏好键")
    tree = ast.parse(text)
    timers = [node for node in ast.walk(tree)
              if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "QTimer"]
    assert timers, "去抖需要一个 QTimer（本用例防止它被换成别的东西）"
    assert "setSingleShot(True)" in text, "去抖必须是一次性定时器（不许常驻轮询）"
    assert "while True" not in text
    # 线程：每次查询一条短命 worker，用完即弃（shutdown 之后一条都不许剩）
    assert "daemon=True" in text, "worker 必须是 daemon（关窗不许拖着进程）"


def test_the_results_view_uses_only_pinned_visual_tokens():
    """零新色值：结果视图的样式全部落在 QSS 的既有令牌上。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    qss = _source(root / "pet" / "assistant" / "assistant_styles.qss")
    module = _source(root / "pet" / "assistant" / "search_ui.py")
    for name in search_ui.QSS_OBJECTS:
        assert f"#{name}" in qss, f"QSS 里缺 `#{name}`（控件会退回默认样式）"
    # 模块自己不许写色值（色值只有一个来源：QSS 模板 + theme 令牌）
    import re

    assert not re.search(r"#[0-9A-Fa-f]{6}\b", module), "Python 侧不许新造色值"
