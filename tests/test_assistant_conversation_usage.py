# -*- coding: utf-8 -*-
"""AUTO-MODEL Task C：**全对话真实用量行**（主脑 + 鱼群角色合计）。

用户口径（`PRODUCT-EXPANSION-REQUEST-2026-11-22.md` 末尾「对话用量」）：

- 输入框下方一条轻量行显示**整个对话累计**的真实 token 与缓存命中；主脑 + 全部鱼群角色
  合并；单轮与各角色明细放展开/悬停；
- **不显示省了多少钱**；供应商真实回报为准；**未报缓存是未知不是 0**，部分缺报要展示覆盖率；
- **撤回不扣已发生用量**；缓存是输入的子集（不重复加）；同一 child 的 resume 各真实回合照算；
- 没有数据就**整行收起**（不摆一个 0），正式产品不许长期摆「?」。

本文件钉纯函数（聚合 / 覆盖率 / 缺报 / 措辞）与取数（把事件折成回合、把 child 折成角色），
以及面板那一格的两条口径：Harness 引擎说真账、旧引擎走既有侧车账。**不联网**：所有事实
都是夹具事件/fixture 客户端。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import conversation_usage as conv_mod  # noqa: E402
from pet.assistant import harness_usage as usage_mod  # noqa: E402
from pet.harness_client import client as client_mod  # noqa: E402


# ---------------------------------------------------------------- 工具
def _event(category: str, turn_id: str, sequence: int, payload=None):
    return SimpleNamespace(
        category=category,
        identity=SimpleNamespace(turn_id=turn_id),
        sequence=sequence,
        payload=payload if payload is not None else {},
    )


def _usage(*rows, complete=True, truncated=False):
    return {"requests": [dict(row) for row in rows],
            "usageComplete": complete, "truncated": truncated}


def _row(input_tokens=100, output_tokens=10, cached=None, source="provider_reported"):
    row = {"requestId": f"req-{input_tokens}-{output_tokens}", "inputTokens": input_tokens,
           "outputTokens": output_tokens, "usageSource": source}
    if cached is not None:
        row["cachedInputTokens"] = cached
    if source == "provider_missing":
        row["estimated"] = {"inputTokens": input_tokens, "outputTokens": output_tokens}
    return row


def _terminal(turn_id: str, sequence: int, usage=None, state="completed"):
    payload = {"terminalState": state}
    if usage is not None:
        payload["usage"] = usage
    return _event("turn_terminal", turn_id, sequence, payload)



def _settled(panel, *, timeout: float = 6.0):
    """冷子任务查询现在在后台线程：等它收口后取已提交的视图（不阻塞调用线程）。"""
    conv_mod.snapshot(panel)
    deadline = time.monotonic() + timeout
    while not conv_mod._background_idle():
        if time.monotonic() > deadline:
            raise AssertionError("子任务用量后台刷新没有收口")
        time.sleep(0.005)
    return conv_mod.snapshot(panel, schedule=False)

# ================================================================ 1. 纯聚合
def test_turn_totals_never_turns_a_missing_cache_report_into_zero():
    """缓存一格：全报 = 数；部分报 = None + 两个计数；一次没报 = None（未知）。"""
    full = usage_mod.turn_totals(_usage(_row(100, 10, 60), _row(50, 5, 25)))
    assert (full.input, full.output, full.cached) == (150, 15, 85)
    assert full.cache_rate == 85 / 150

    partial = usage_mod.turn_totals(_usage(_row(100, 10, 60), _row(100, 10)))
    assert partial.cached is None, "部分缺报不许把报了的那几次当全量"
    assert (partial.cache_reported, partial.cache_unreported) == (1, 1)
    assert partial.cache_rate is None

    none = usage_mod.turn_totals(_usage(_row(100, 10), _row(40, 4)))
    assert none.cached is None and none.cache_reported == 0
    assert none.cache_rate is None


def test_cached_is_a_subset_of_input_and_is_never_added_twice():
    """缓存是输入的子集：tokens = 输入 + 输出（不再加缓存）。"""
    totals = usage_mod.turn_totals(_usage(_row(1000, 200, 600)))
    line = usage_mod.conversation_line(totals=totals, turns=1)
    # 2026-11-23 复审 P1：行上是一把紧凑尺（`1.2k`），缓存不再加进总数（不是 1.8k）
    assert "1.2k tokens" in line, line
    assert "1.8k" not in line, line
    assert "缓存 60%" in line, line


def test_a_turn_without_any_usage_block_is_not_a_zero():
    assert usage_mod.turn_totals(None) is None
    assert usage_mod.turn_totals({"requests": []}) is None
    assert usage_mod.conversation_line(totals=None, turns=0) == "", (
        "没有数据就整行收起，不摆一个 0")


def test_estimates_are_marked_approximate_and_counted():
    """有 `provider_missing` 的行：数字前加「约」并说清几次无报文（估算）。"""
    totals = usage_mod.turn_totals(_usage(
        _row(100, 10, 60), _row(50, 5, source="provider_missing")))
    assert totals.estimated is True and totals.missing == 1
    line = usage_mod.conversation_line(totals=totals, turns=1)
    assert "约 " in line, line
    assert "含 1 次无报文（估算）" in line, line


def test_partial_coverage_and_partial_cache_are_both_visible():
    """覆盖率与缓存缺报是两件事，各自说各的，都不许折成 0。"""
    totals = usage_mod.turn_totals(_usage(_row(100, 10, 60), _row(90, 9)))
    line = usage_mod.conversation_line(totals=totals, turns=2, coverage=(2, 5))
    assert "缓存部分未知（1/2 次未报）" in line, line
    assert "覆盖 2/5 轮" in line, line


def test_the_line_never_mentions_money():
    totals = usage_mod.turn_totals(_usage(_row(100, 10, 60)))
    for text in (usage_mod.conversation_line(totals=totals, turns=1),
                 usage_mod.conversation_detail(
                     totals=totals, turn_rows=[("第 1 轮", totals)],
                     roles=[("主脑", totals)])):
        for word in ("元", "¥", "$", "省了", "花费", "费用"):
            assert word not in text, (word, text)


def test_detail_splits_input_output_cache_coverage_and_roles():
    """详情：输入 / 输出 / 缓存 / 覆盖率 + 各角色 + 最近几轮（单轮只出现在这里）。"""
    totals = usage_mod.turn_totals(_usage(_row(1000, 200, 600)))
    role = usage_mod.turn_totals(_usage(_row(300, 30, 120)))
    detail = usage_mod.conversation_detail(
        totals=totals, turn_rows=[("第 1 轮", totals)], roles=[("力工", role)],
        coverage=(3, 4))
    assert "输入 1k" in detail and "输出 200" in detail and "缓存 60%" in detail
    assert "回合覆盖：3/4" in detail
    assert "力工：输入 300 · 输出 30 · 缓存 40%" in detail
    assert "最近几轮" in detail and "第 1 轮" in detail


# ================================================================ 2. 折事件
def test_folding_keeps_every_turn_and_ignores_a_repeated_terminal():
    events = [
        _event("user_intent", "turn:a", 1),
        _terminal("turn:a", 2, _usage(_row(100, 10, 60))),
        _terminal("turn:a", 3, _usage(_row(999, 99))),          # 重复终态：不翻案
        _terminal("turn:b", 4, _usage(_row(200, 20, 100))),
        _terminal("turn:c", 5, None),                            # 终态但没用量块
    ]
    turns, partial = conv_mod.fold_turns(events)
    assert [turn for turn, _ in turns] == ["turn:a", "turn:b"]
    assert partial is False
    assert usage_mod.merge_totals(
        usage_mod.turn_totals(usage) for _, usage in turns).input == 300


def test_a_partial_retained_window_is_reported_as_partial():
    """保留窗口从序列 5 开始 ⇒ 前面的回合没读到，覆盖率要说，不假装整条会话。"""
    _turns, partial = conv_mod.fold_turns([_terminal("turn:x", 5, _usage(_row(1, 1)))])
    assert partial is True


def test_a_cancelled_turn_keeps_its_usage():
    """撤回/停止不扣已发生的用量：终态是 cancelled 也照算。"""
    events = [_terminal("turn:a", 1, _usage(_row(100, 10, 60)), state="cancelled")]
    turns, _partial = conv_mod.fold_turns(events)
    totals = usage_mod.merge_totals(usage_mod.turn_totals(u) for _, u in turns)
    assert totals.input == 100 and totals.output == 10


# ================================================================ 3. 取数（主脑 + 角色）
class _FakeReport:
    def __init__(self, usage):
        self.requests = tuple(usage["requests"])
        self.usage_complete = bool(usage.get("usageComplete"))
        self.missing_request_ids = ()
        self.truncated = bool(usage.get("truncated"))


class _FakeChild:
    def __init__(self, task_id, phase="settled", role="力工", model="m-child"):
        self.task_id = task_id
        self.phase = phase
        self.role_name = role
        self.execution_model_id = model


class _FakeClient:
    """只实现本模块用到的四个只读口（不联网、不起线程）。"""

    profile_id = "profile:test"
    backend_id = "backend:test"

    def __init__(self, parent_events, children=None, child_usage=None,
                 child_events=None, list_error=None):
        self._parent = list(parent_events)
        self._children = list(children or ())
        self._child_usage = dict(child_usage or {})
        self._child_events = dict(child_events or {})
        self._list_error = list_error
        self.calls: list[tuple] = []

    def projection(self, identity):
        key = getattr(identity, "session_id", "")
        events = self._child_events.get(key, self._parent if key.startswith("session:parent")
                                       else [])
        return SimpleNamespace(events=tuple(events))

    def list_tasks(self, identity, *, turn_id=""):
        self.calls.append(("task.list", turn_id))
        if self._list_error is not None:
            raise self._list_error
        return SimpleNamespace(children=tuple(self._children))

    def read_child(self, identity, task_id, *, turn_id=""):
        self.calls.append(("task.read", task_id))
        child = next((item for item in self._children if item.task_id == task_id), None)
        coordinates = None
        if child is not None:
            suffix = task_id.rsplit(":", 1)[-1]
            coordinates = (f"session:child{suffix}", f"branch:child{suffix}")
        return SimpleNamespace(child_identity=coordinates)

    def usage(self, identity, *, turn_id=None, limit_rows=64):
        self.calls.append(("usage.query", identity.session_id))
        usage = self._child_usage.get(identity.session_id)
        if usage is None:
            raise RuntimeError("没有终态")
        return _FakeReport(usage)


def _panel_with(client, session_id="session:parent:one"):
    assistant = SimpleNamespace(
        client=lambda: client,
        identity=lambda sid, **_: SimpleNamespace(session_id=sid),
    )
    lane = SimpleNamespace(_assistant=assistant, harness_session_id=lambda: session_id)
    return SimpleNamespace(_harness_lane=lane, config=None)


def test_main_brain_turns_and_child_roles_are_added_up():
    """主脑 2 轮 + 一个角色 ⇒ 合计是两者之和；详情里角色单独一行。"""
    conv_mod.reset_cache()
    client = _FakeClient(
        parent_events=[_terminal("turn:a", 1, _usage(_row(1000, 100, 600))),
                       _terminal("turn:b", 2, _usage(_row(500, 50, 300)))],
        children=[_FakeChild("task:1")],
        child_usage={"session:child1": _usage(_row(300, 30, 120))},
    )
    view = _settled(_panel_with(client))
    assert view.totals.input == 1800 and view.totals.output == 180
    line = view.text()
    assert "本对话 2k tokens" in line, line
    # 缓存率的分母是**全部输入**（主脑 1,500 + 角色 300），分子是 900 + 120 ⇒ 57%
    assert "缓存 57%" in line, line
    detail = view.detail()
    assert "力工" in detail and "300" in detail


def test_a_child_that_cannot_be_read_is_unknown_not_zero():
    """child 身份读不到 / usage 读不到 ⇒ 说"读不到"，合计里不加 0 也不假装没有这个角色。"""
    conv_mod.reset_cache()
    client = _FakeClient(
        parent_events=[_terminal("turn:a", 1, _usage(_row(100, 10, 60)))],
        children=[_FakeChild("task:x")],
        child_usage={},           # usage.query 会抛
    )
    view = _settled(_panel_with(client))
    assert view.totals.input == 100, "读不到的角色不许把主脑的数改掉"
    assert view.roles_unknown == 1
    assert "1 个角色的用量读不到" in view.detail()
    assert "本对话 110 tokens" in view.text(), view.text()
    assert "1 个角色读不到" in view.text(), (
        "角色读不到也要在**这一行**看得见（不展开也能知道有一格缺口）")


def test_task_list_failure_does_not_turn_into_no_roles_silently():
    conv_mod.reset_cache()
    client = _FakeClient(
        parent_events=[_terminal("turn:a", 1, _usage(_row(100, 10, 60)))],
        list_error=RuntimeError("读不到"),
    )
    view = _settled(_panel_with(client))
    assert view.roles == (), "问不到 child 时不许编出角色"
    assert view.totals.input == 100


def test_a_resumed_child_counts_every_real_turn_it_has_attached():
    """同一 child resume 过：它自己投影里的每个终态照算（不是只算最后一回合）。"""
    conv_mod.reset_cache()
    client = _FakeClient(
        parent_events=[_terminal("turn:a", 1, _usage(_row(100, 10, 60)))],
        children=[_FakeChild("task:r")],
        child_events={"session:childr": [
            _terminal("turn:r1", 1, _usage(_row(100, 10, 60))),
            _terminal("turn:r2", 2, _usage(_row(200, 20, 120))),
        ]},
    )
    view = _settled(_panel_with(client))
    assert view.totals.input == 400, view.totals
    assert view.roles_latest_only == 0, "有投影就别退到最近一回合"


def test_a_child_read_only_through_usage_query_is_flagged_as_latest_only():
    """没附着投影时退到 `usage.query`（该分支最近一回合），详情如实注明口径。"""
    conv_mod.reset_cache()
    client = _FakeClient(
        parent_events=[_terminal("turn:a", 1, _usage(_row(100, 10, 60)))],
        children=[_FakeChild("task:l")],
        child_usage={"session:childl": _usage(_row(50, 5, 25))},
    )
    view = _settled(_panel_with(client))
    assert view.roles_latest_only == 1
    assert "按最近一回合合计" in view.detail()
    assert view.totals.input == 150


def test_a_second_refresh_asks_the_engine_nothing_new():
    """稳态：同一批回合再折一次**不再发 RPC**（问过的父回合记在会话缓存里）。"""
    conv_mod.reset_cache()
    client = _FakeClient(
        parent_events=[_terminal("turn:a", 1, _usage(_row(100, 10, 60)))],
        children=[_FakeChild("task:1", phase="settled")],
        child_usage={"session:child1": _usage(_row(50, 5, 25))},
        # 投影已经可读 ⇒ 第一次就是全回合口径（`latest` 才会有有界重探，见 P1-2 用例）
        child_events={"session:child1": [
            _terminal("turn:c1", 1, _usage(_row(50, 5, 25)))]},
    )
    panel = _panel_with(client)
    first = _settled(panel)
    calls_first = len(client.calls)
    second = _settled(panel)
    assert len(client.calls) == calls_first, (
        f"第二次刷新又发了 {len(client.calls) - calls_first} 条请求：{client.calls}")
    assert second.text() == first.text()


def test_no_turns_at_all_hides_the_whole_line():
    conv_mod.reset_cache()
    view = conv_mod.snapshot(_panel_with(_FakeClient(parent_events=[])))
    assert view.text() == ""
    assert usage_mod.conversation_line(totals=None, turns=0) == ""


def test_without_an_attached_engine_there_is_nothing_to_show():
    """引擎没接上（没有 assistant）⇒ 空结论，不拿旧引擎的侧车账冒充。"""
    conv_mod.reset_cache()
    panel = SimpleNamespace(_harness_lane=SimpleNamespace(_assistant=None,
                                                         harness_session_id=lambda: "s"))
    assert _settled(panel).text() == ""


# ================================================================ 4. 面板那一格
def test_the_light_cell_shows_the_conversation_line_on_harness_and_hides_when_empty(
        tmp_path, monkeypatch):
    """输入区下方那一格：Harness 引擎 = 本对话累计；没有数据整行收起（不是 0）。"""
    from PySide6.QtWidgets import QApplication

    from pet.assistant import panel as panel_mod
    from tests.test_assistant_panel import _panel, _pump_deferred

    app = QApplication.instance() or QApplication([])
    panel, _service, _cfg = _panel(tmp_path)
    try:
        monkeypatch.setattr(conv_mod, "engine_is_harness", lambda _panel: True)
        monkeypatch.setattr(conv_mod, "refresh",
                            lambda _panel: ("本对话 1,234 tokens · 缓存 62%",
                                            "本对话：输入 1,000 · 输出 234 · 缓存 62%"))
        panel.refresh_usage()
        app.processEvents()
        assert panel.usage_text() == "本对话 1,234 tokens · 缓存 62%"
        assert panel.usage_label.isHidden() is False
        assert "输入 1,000" in panel.usage_label.toolTip()

        monkeypatch.setattr(conv_mod, "refresh", lambda _panel: ("", ""))
        panel.refresh_usage()
        app.processEvents()
        assert panel.usage_text() == ""
        assert panel.usage_label.isHidden() is True, "没有数据必须整行收起"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_usage_cell_sits_below_the_composer_and_takes_no_space_without_data(
        tmp_path, monkeypatch):
    """位置判据（复审 Important）：那一格在**输入框下方**、右对齐，无数据时零高。

    同一格、同一份数据，只是位置（用户口径是"输入框下方"）。四条：
    ① 有数据 ⇒ 顶边在 composer 底边之下、与输入框同一条内容轴、文本右对齐；
    ② 它不抢宽度：输入框宽度在有数据与无数据两态下相同；
    ③ 无数据 ⇒ 整格隐藏，底栏高度回落到"没有这一格"的值（不占空间）；
    ④ 有数据时底栏只长高这一行（不是多出一张卡片/第二行）。
    """
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtWidgets import QApplication

    from pet.assistant import conversation_usage as conv
    from tests.test_assistant_panel import _panel, _pump_deferred

    app = QApplication.instance() or QApplication([])

    def settle(rounds: int = 4) -> None:
        for _ in range(rounds):
            app.processEvents()

    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        settle()
        monkeypatch.setattr(conv, "engine_is_harness", lambda _panel: True)
        monkeypatch.setattr(conv, "refresh", lambda _panel: ("", ""))
        panel.refresh_usage()
        settle()
        bottom = panel.composer.parentWidget()
        without = bottom.height()
        composer_width = panel.composer.width()
        assert panel.usage_label.isHidden() is True

        monkeypatch.setattr(
            conv, "refresh",
            lambda _panel: ("本对话 1,234 tokens · 缓存 62%", "输入 1,000 · 输出 234"))
        panel.refresh_usage()
        settle()
        label = panel.usage_label
        composer = panel.composer.geometry()
        assert label.isVisibleTo(panel) is True
        assert label.geometry().top() >= composer.bottom(), (
            f"用量那一格跑到输入框上方了：label.top={label.geometry().top()} "
            f"composer.bottom={composer.bottom()}")
        assert label.geometry().left() == composer.left(), (
            "这一格与输入框不在同一条内容轴上")
        assert int(label.alignment()) & int(_Qt.AlignmentFlag.AlignRight), (
            "这一格的文字没有右对齐")
        assert panel.composer.width() == composer_width, "它把输入框挤窄了"
        assert bottom.height() > without, "有数据时底栏该长高这一行"
        assert bottom.height() - without <= 26, (
            f"底栏多长了 {bottom.height() - without}px：这一格只该是一行轻量读数")

        monkeypatch.setattr(conv, "refresh", lambda _panel: ("", ""))
        panel.refresh_usage()
        settle(8)
        assert panel.usage_label.isHidden() is True
        assert bottom.height() == without, (
            f"没有数据时它仍占空间：{bottom.height()} vs {without}")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_legacy_engine_path_keeps_its_own_sidecar_numbers(tmp_path, monkeypatch):
    """旧引擎：这一格仍读它自己的侧车账（任务 C 不抢那条路）。"""
    from PySide6.QtWidgets import QApplication

    from pet.assistant import conversation_usage as conv
    from tests.test_assistant_panel import _panel, _pump_deferred

    app = QApplication.instance() or QApplication([])
    panel, _service, _cfg = _panel(tmp_path)
    try:
        monkeypatch.setattr(conv, "engine_is_harness", lambda _panel: False)
        monkeypatch.setattr(panel_mod_usage(), "usage_line",
                            lambda turn, cumulative, unflushed: "本轮 12 · 累计 345")
        panel.refresh_usage()
        app.processEvents()
        assert panel.usage_text() == "本轮 12 · 累计 345"
    finally:
        panel.deleteLater()
        _pump_deferred()


def panel_mod_usage():
    """面板那一格走的旧引擎模块（懒加载代理背后的真模块）。"""
    import sys

    return sys.modules["pet.assistant.usage"]


def test_switching_sessions_reads_each_conversations_own_ledger():
    """恢复/换会话：这一格读的是**当前会话**的账，别的会话的累计不许跟过来。

    也不需要新账本：每条会话的账都在它自己的事件流里，重新折一次就回来了
    （同一进程内换回来看到的是同一份数）。
    """
    conv_mod.reset_cache()

    class _PerSession:
        profile_id = "profile:test"
        backend_id = "backend:test"

        def __init__(self):
            self.by_session = {
                "session:one": [_terminal("turn:a", 1, _usage(_row(100, 10, 60)))],
                "session:two": [_terminal("turn:b", 1, _usage(_row(900, 90, 540)))],
            }

        def projection(self, identity):
            return SimpleNamespace(events=tuple(self.by_session.get(identity.session_id, ())))

        def list_tasks(self, identity, *, turn_id=""):
            return SimpleNamespace(children=())

    client = _PerSession()
    first = _settled(_panel_with(client, "session:one"))
    second = _settled(_panel_with(client, "session:two"))
    back = _settled(_panel_with(client, "session:one"))
    assert "110 tokens" in first.text(), first.text()
    assert "990 tokens" in second.text(), second.text()
    assert back.text() == first.text(), "换回来还是那条会话自己的数"


# ================================================================ 7b. 鱼群请求池摘要（task.list 快照）
class _PoolClient:
    """只读替身：投影有一轮终态，`task.list` 返回一份服务端形状的快照。"""

    profile_id = "profile:test"
    backend_id = "backend:test"

    def __init__(self, listing):
        self.listing = listing
        self.calls: list[tuple] = []

    def projection(self, identity):
        if str(identity.session_id).startswith("session:parent"):
            return SimpleNamespace(events=(_terminal("turn:a", 1, _usage(_row(100, 10, 60))),))
        return SimpleNamespace(events=())

    def list_tasks(self, identity, *, turn_id=""):
        self.calls.append(("task.list", turn_id))
        return self.listing

    def read_child(self, identity, task_id, *, turn_id=""):
        self.calls.append(("task.read", task_id))
        return SimpleNamespace(child_identity=None)


def _pool_child(task_id, phase, reserved):
    return {
        "taskId": task_id, "parentTurnId": "turn:a",
        "childSessionId": f"session:{task_id}", "workspaceMode": "read_only",
        "phase": phase, "reservedRequests": reserved,
    }


def _pool_listing(*, children=(), **fields):
    payload = {
        "kind": "taskList", "parentTurnId": "turn:a", "maxChildren": 4,
        "workRequestLimit": 31, "poolRequestLimit": 32,
        "children": list(children),
    }
    payload.update(fields)
    return client_mod.TaskList.from_wire(payload)


def test_children_usage_counts_the_server_total_once_and_shows_each_role():
    conv_mod.reset_cache()
    usage = dict(inputTokens=300, outputTokens=30, cachedInputTokens=120, reasoningTokens=10)
    child = dict(_pool_child("task:1", "settled", 4), role={"name": "力工"}, usage=usage)
    listing = _pool_listing(children=[child], childrenUsage=usage)
    client = _PoolClient(listing)
    panel = _panel_with(client)
    view = _settled(panel)
    assert "主任务 110 + 子任务 330 = 合计 440 tokens" in view.detail()
    assert "力工：输入 300 · 输出 30" in view.detail()
    assert "本对话 440 tokens" in view.text() and "缓存 45%" in view.text()
    before = list(client.calls)
    assert _settled(panel).detail() == view.detail()
    assert client.calls == before


def test_children_usage_missing_never_sums_partial_rows_or_fakes_zero():
    for fields in ({}, {"childrenUsage": None}):
        conv_mod.reset_cache()
        children = [_pool_child("task:1", "settled", 2), _pool_child("task:2", "settled", 2)]
        if fields:
            children[0].update(usage=dict(inputTokens=300, outputTokens=30))
            children[1].update(usage=None, usageUnavailableReason="missing_usage")
        view = _settled(_panel_with(_PoolClient(_pool_listing(children=children, **fields))))
        assert "= 合计" not in view.detail() and "子任务 0" not in view.detail()
        assert "missing_usage" not in view.detail() and "childrenUsage" not in view.detail()
        assert "未提供" in view.text()
        if fields:
            assert "子任务合计未提供" in view.detail()
            assert "本对话 440" not in view.text()


def test_children_usage_needs_matching_complete_main_turn():
    usage = dict(inputTokens=300, outputTokens=30, cachedInputTokens=None, reasoningTokens=None)
    for main in (None, _usage(_row(), truncated=True), _usage(_row(), complete=False),
                 _usage({"inputTokens": 12}), _usage(_row(source="provider_missing"))):
        conv_mod.reset_cache()
        child = dict(_pool_child("task:1", "settled", 4), usage=usage)
        client = _PoolClient(_pool_listing(children=[child], childrenUsage=usage))
        client.projection = lambda identity: SimpleNamespace(events=(_terminal("turn:a", 1, main),))
        view = _settled(_panel_with(client))
        assert "子任务合计 330 tokens" in view.detail() and "主任务用量不完整" in view.detail()
        assert "= 合计" not in view.detail() and "本对话 440" not in view.text()
        assert view.text() and "缓存 0%" not in view.text()


def test_children_usage_keeps_turn_numbers_when_a_parent_has_no_usage():
    conv_mod.reset_cache()
    client = _FakeClient([_terminal("turn:x", 1), _terminal("turn:a", 2, _usage(_row()))])
    child = dict(_pool_child("task:1", "settled", 4), usage=dict(inputTokens=10, outputTokens=5))
    listings = {
        "turn:x": _pool_listing(parentTurnId="turn:x", childrenUsage=None),
        "turn:a": _pool_listing(children=[child], childrenUsage=dict(inputTokens=70, outputTokens=8)),
    }
    client.list_tasks = lambda identity, turn_id: listings[turn_id]
    view = _settled(_panel_with(client))
    assert "第 2 轮：主任务 110 + 子任务 78 = 合计 188 tokens" in view.detail()
    assert "第 2 轮：输入 100" in view.detail()
    assert "本对话 188 tokens" in view.text()


def test_children_usage_names_the_bounded_window_in_long_conversations():
    conv_mod.reset_cache()
    limit = conv_mod.MAX_PARENT_TURNS
    client = _FakeClient([_terminal(f"turn:{i}", i, _usage(_row())) for i in range(1, limit + 2)])
    usage = dict(inputTokens=10, outputTokens=5)

    def listing(identity, turn_id):
        client.calls.append(turn_id)
        child = dict(_pool_child(f"task:{turn_id}", "settled", 1), parentTurnId=turn_id, usage=usage)
        return _pool_listing(parentTurnId=turn_id, children=[child], childrenUsage=usage)

    client.list_tasks = listing
    view = _settled(_panel_with(client))
    assert "turn:1" not in client.calls
    assert f"子任务仅计最近 {limit} 轮" in view.text()
    assert f"子任务仅计最近 {limit} 轮" in view.detail()


def test_children_usage_from_another_parent_is_not_added():
    conv_mod.reset_cache()
    listing = _pool_listing(parentTurnId="turn:other", childrenUsage=dict(inputTokens=77, outputTokens=8))
    view = _settled(_panel_with(_PoolClient(listing)))
    assert "= 合计" not in view.detail() and "本对话 110 tokens" in view.text()


def test_the_pool_summary_shows_used_reserved_available_pending_and_queued():
    """有限池：已用/上限、预留、可用、未收尾、排队都来自 task.list 快照。"""
    conv_mod.reset_cache()
    listing = _pool_listing(
        children=(_pool_child("task:1", "running", 4),
                  _pool_child("task:2", "queued", 0)),
        budgetMode="finite", available=16, pendingChildren=2, queuedChildren=1,
        reservedRequestsTotal=4,
        ledger={"spent": 12, "reservedByChild": {"task:1": 4}},
    )
    view = _settled(_panel_with(_PoolClient(listing)))
    assert view.pool_budget.budget_mode == "finite"
    assert view.pool_budget.reserved_total == 4
    line = view.budget_line()
    assert line == (
        "本轮请求次数：12/32 · 为子任务预留 4 · 可用 16 · 进行中 2 · 排队中 1"
    ), line
    assert line in view.detail(), view.detail()


def test_an_unbounded_pool_is_not_written_as_zero_over_zero():
    """无上限：写「不限」+ 已用/预留，不摆 0/0，也不把 available 的空值写成 0。"""
    conv_mod.reset_cache()
    listing = _pool_listing(
        children=(_pool_child("task:1", "running", 4),),
        budgetMode="unbounded", available=None, poolRequestLimit=None,
        pendingChildren=1, queuedChildren=0, reservedRequestsTotal=4,
        ledger={"spent": 12, "reservedByChild": {"task:1": 4}},
    )
    view = _settled(_panel_with(_PoolClient(listing)))
    line = view.budget_line()
    assert line == (
        "本轮请求次数：12 · 不限 · 为子任务预留 4 · 进行中 1 · 排队中 0"
    ), line
    assert "0/0" not in line and "可用" not in line


def test_missing_pool_facts_are_unknown_and_reserved_is_not_recomputed_by_the_client():
    """缺字段写未知：老服务端（无预算字段）与只有 ledger 没有 reservedRequestsTotal 都不填假数。"""
    conv_mod.reset_cache()
    legacy = _pool_listing(children=())
    view = _settled(_panel_with(_PoolClient(legacy)))
    assert view.budget_line() == "子任务用量：未知（预算信息未提供）"
    assert "未知" in view.detail()

    conv_mod.reset_cache()
    partial = _pool_listing(
        budgetMode="finite", available=16, poolRequestLimit=32,
        pendingChildren=0, queuedChildren=0, reservedRequestsTotal=None,
        ledger={"spent": 12, "reservedByChild": {"task:1": 4}},
    )
    view = _settled(_panel_with(_PoolClient(partial)))
    line = view.budget_line()
    assert line == (
        "本轮请求次数：12/32 · 为子任务预留 未知 · 可用 16 · 进行中 0 · 排队中 0"
    ), "产品不许自己从 ledger.reservedByChild 重算预留: " + line

    conv_mod.reset_cache()
    no_counts = _pool_listing(
        budgetMode="finite", available=16, poolRequestLimit=32, reservedRequestsTotal=4,
        pendingChildren=None, queuedChildren=None,
        ledger={"spent": 12, "reservedByChild": {}},
    )
    view = _settled(_panel_with(_PoolClient(no_counts)))
    assert "进行中 未知 · 排队中 未知" in view.budget_line()


# ================================================================ 8. Astra P1（缓存隔离 / 升级 / 文案）
def _branch_panel(client, session_id="session:parent:one", branch="branch:default"):
    assistant = SimpleNamespace(
        client=lambda: client,
        identity=lambda sid, branch_id=branch: SimpleNamespace(
            session_id=sid, branch_id=branch_id))
    lane = SimpleNamespace(_assistant=assistant, harness_session_id=lambda: session_id)
    return SimpleNamespace(_harness_lane=lane, config=None)


class _BranchClient:
    """按 **(session, branch)** 分桶的替身：投影与 usage 都按分支各自独立。"""

    profile_id = "profile:test"
    backend_id = "backend:test"

    def __init__(self, by_branch, children=(), usage_by_child=None):
        self.by_branch = dict(by_branch)
        self.children = list(children)
        self.usage_by_child = dict(usage_by_child or {})
        self.calls = []

    def projection(self, identity):
        key = (identity.session_id, identity.branch_id)
        return SimpleNamespace(events=tuple(self.by_branch.get(key, ())))

    def list_tasks(self, identity, *, turn_id=""):
        self.calls.append(("task.list", identity.branch_id, turn_id))
        return SimpleNamespace(children=tuple(self.children))

    def read_child(self, identity, task_id, *, turn_id=""):
        suffix = task_id.rsplit(":", 1)[-1]
        # child 会话带上**父分支**：同一 task id 在两个分支上就是两段独立历史（Astra P1-1）
        tag = "".join(ch for ch in str(identity.branch_id) if ch.isalnum())[:8]
        return SimpleNamespace(child_identity=(f"session:ch{suffix}{tag}",
                                              f"branch:ch{suffix}{tag}"))

    def usage(self, identity, *, turn_id=None, limit_rows=64):
        self.calls.append(("usage.query", identity.session_id))
        rows = self.usage_by_child.get(identity.session_id)
        if rows is None:
            raise RuntimeError("没有终态")
        return _FakeReport(rows)


def test_the_child_cache_is_keyed_by_branch_not_just_the_session():
    """P1-1：同一会话两个分支用同一个 task id ⇒ 各算各的，不许串账。"""
    conv_mod.reset_cache()
    turn = _terminal("turn:a", 1, _usage(_row(100, 10, 60)))
    client = _BranchClient(
        {("session:parent:one", "branch:default"): [turn],
         ("session:parent:one", "branch:new"): [_terminal("turn:a", 1,
                                                          _usage(_row(100, 10, 60)))]},
        children=[_FakeChild("task:x")],
        usage_by_child={"session:chxbranchde": _usage(_row(500, 50, 300)),
                        "session:chxbranchne": _usage(_row(7, 1, 0))})
    left = _settled(_branch_panel(client, branch="branch:default"))
    right = _settled(_branch_panel(client, branch="branch:new"))
    assert left.totals.input == 100 + 500, left.totals
    assert right.totals.input == 100 + 7, (
        f"分支 B 拿到的是分支 A 的角色用量：{right.totals}")
    branches = [call[1] for call in client.calls if call[0] == "task.list"]
    assert branches == ["branch:default", "branch:new"], client.calls


def test_a_settled_child_upgrades_from_latest_to_its_full_projection():
    """P1-2：先 `usage.query`（最近一回合），投影迟到之后必须升级为全回合合计。"""
    conv_mod.reset_cache()
    client = _BranchClient(
        {("session:parent:one", "branch:default"): [
            _terminal("turn:a", 1, _usage(_row(100, 10, 60)))]},
        children=[_FakeChild("task:u", phase="settled")],
        usage_by_child={"session:chubranchde": _usage(_row(50, 5, 25))})
    panel = _branch_panel(client)
    first = _settled(panel)
    assert first.roles_latest_only == 1, first
    assert first.totals.input == 150

    # 投影迟到（attach 之后可读）：两个真实回合
    client.by_branch[("session:chubranchde", "branch:chubranchde")] = [
        _terminal("turn:u1", 1, _usage(_row(200, 20, 120))),
        _terminal("turn:u2", 2, _usage(_row(300, 30, 180)))]
    second = _settled(panel)
    assert second.roles_latest_only == 0, "升级之后不许再宣称「最近一回合」"
    assert second.totals.input == 100 + 500, second.totals

    # 升级成功之后不再重复探（有界）
    calls = len(client.calls)
    third = _settled(panel)
    assert len(client.calls) == calls, "已升级的 child 不许再轮询"
    assert third.text() == second.text()


def test_an_upgrade_that_stays_unavailable_is_reported_honestly_and_bounded():
    """P1-2 反面：投影一直读不到 ⇒ 保留 latest 口径并诚实标出，且尝试次数有界。"""
    conv_mod.reset_cache()
    client = _BranchClient(
        {("session:parent:one", "branch:default"): [
            _terminal("turn:a", 1, _usage(_row(100, 10, 60)))]},
        children=[_FakeChild("task:v", phase="settled")],
        usage_by_child={"session:chvbranchde": _usage(_row(50, 5, 25))})
    panel = _branch_panel(client)
    for _ in range(conv_mod.MAX_UPGRADE_TRIES + 3):
        view = _settled(panel)
    assert view.roles_latest_only == 1, "读不到就照实说「最近一回合」"
    assert "按最近一回合合计" in view.detail()
    probes = [call for call in client.calls if call[0] == "usage.query"]
    assert len(probes) <= conv_mod.MAX_UPGRADE_TRIES + 1, probes


def test_the_contradiction_refusal_never_tells_the_user_to_edit_max_output():
    """Astra P1-3：最大输出输入框已删 ⇒ 文案不许再让用户"改小模型最大输出"。"""
    from pet.assistant import harness_session as session_mod

    class _Contradicting:
        context_window = 1000
        max_output_tokens = 2000
        max_tokens = 512

    _argv, refusal, facts = session_mod._model_limits(_Contradicting())
    assert refusal, "矛盾事实必须被拒（不伪造自动修复）"
    assert "最大输出" not in refusal.replace("输出上限", ""), refusal
    assert "请改小" not in refusal, refusal
    assert "刷新" in refusal or "重新识别" in refusal, refusal
    assert "上下文窗口" in refusal, refusal
    assert facts.get("effectiveOutput", "missing") is None


# ================================================================ 9. Astra 复审：失败不降级 / 文案可执行
def test_a_failed_upgrade_keeps_the_last_real_latest_totals_and_stays_bounded():
    """Astra P1-2 反例：拿到过 latest 之后，投影与 usage **同时**读不到 ⇒ 不许降级成"没有账"。"""
    conv_mod.reset_cache()
    client = _BranchClient(
        {("session:parent:one", "branch:default"): [
            _terminal("turn:a", 1, _usage(_row(100, 10, 60)))]},
        children=[_FakeChild("task:k", phase="settled")],
        usage_by_child={"session:chkbranchde": _usage(_row(50, 5, 25))})
    panel = _branch_panel(client)
    first = _settled(panel)
    assert first.roles_latest_only == 1 and first.totals.input == 150

    # 投影仍不可读 + usage.query 开始失败
    client.usage_by_child.clear()
    second = _settled(panel)
    assert second.totals.input == 150, (
        f"一次读失败把已知的 latest 数字降成了没有账：{second.totals}")
    assert second.roles_latest_only == 1 and "按最近一回合" in second.detail()
    assert second.roles_unknown == 0, "旧的 latest 账还在，不许报成读不到"

    # 有界：最多再探 MAX_UPGRADE_TRIES 次，之后一条都不发
    for _ in range(conv_mod.MAX_UPGRADE_TRIES + 3):
        _settled(panel)
    calls = len([c for c in client.calls if c[0] == "usage.query"])
    _settled(panel)
    assert len([c for c in client.calls if c[0] == "usage.query"]) == calls, (
        "尝试次数已经到上限，还在无限重探")


def test_a_recovered_projection_still_upgrades_within_the_remaining_quota():
    """失败一次之后投影恢复：只要还有配额就仍能升级成全回合合计。"""
    conv_mod.reset_cache()
    client = _BranchClient(
        {("session:parent:one", "branch:default"): [
            _terminal("turn:a", 1, _usage(_row(100, 10, 60)))]},
        children=[_FakeChild("task:m", phase="settled")],
        usage_by_child={"session:chmbranchde": _usage(_row(50, 5, 25))})
    panel = _branch_panel(client)
    assert _settled(panel).roles_latest_only == 1
    client.usage_by_child.clear()
    assert _settled(panel).totals.input == 150      # 失败一次，账不变

    client.by_branch[("session:chmbranchde", "branch:chmbranchde")] = [
        _terminal("turn:m1", 1, _usage(_row(200, 20, 120))),
        _terminal("turn:m2", 2, _usage(_row(300, 30, 180)))]
    upgraded = _settled(panel)
    assert upgraded.roles_latest_only == 0, "还在配额内，投影恢复后必须升级"
    assert upgraded.totals.input == 600, upgraded.totals


def test_a_child_that_never_has_a_ledger_is_bounded_too():
    """首次就完全读不到：unknown 重试也要封顶（不许把 totals is None 当无限触发器）。"""
    conv_mod.reset_cache()
    client = _BranchClient(
        {("session:parent:one", "branch:default"): [
            _terminal("turn:a", 1, _usage(_row(100, 10, 60)))]},
        children=[_FakeChild("task:n", phase="settled")],
        usage_by_child={})                                  # usage.query 直接抛
    panel = _branch_panel(client)
    for _ in range(conv_mod.MAX_UPGRADE_TRIES + 3):
        view = _settled(panel)
    assert view.roles_unknown == 1, view
    probes = len([c for c in client.calls if c[0] == "usage.query"])
    assert probes <= conv_mod.MAX_UPGRADE_TRIES + 1, probes


def test_the_contradiction_message_only_points_at_actions_the_ui_really_offers():
    """Astra P1-3 复审：已有窗口 ⇒ 设置页不显示覆盖入口，文案不许再让人"覆盖窗口"。"""
    from pet.assistant import harness_session as session_mod

    class _Contradicting:
        context_window = 8192
        max_output_tokens = 16384
        max_tokens = 512

    _argv, refusal, _facts = session_mod._model_limits(_Contradicting())
    assert "获取模型" in refusal or "重新识别" in refusal, refusal
    assert "覆盖" not in refusal, f"文案让人去做界面上没有的动作：{refusal}"
    assert "端点" not in refusal and "目录" not in refusal, (
        f"把内部排查作业甩给普通用户：{refusal}")
    assert "最大输出" not in refusal.replace("输出上限", ""), refusal


# ================================================================ 10. Astra 三审：unsettled 不得无限读
def _unsettled_client(phase="running", rows=None, projection=()):
    client = _BranchClient(
        {("session:parent:one", "branch:default"): [
            _terminal("turn:a", 1, _usage(_row(100, 10, 60)))]},
        children=[_FakeChild("task:z", phase=phase)],
        usage_by_child={"session:chzbranchde": _usage(rows or _row(50, 5, 25))})
    client.by_branch[("session:chzbranchde", "branch:chzbranchde")] = list(projection)
    return client


def test_an_unsettled_child_is_not_probed_on_every_refresh():
    """三审 P1-2：同一 unsettled phase、没有新事实 ⇒ 跨刷新不许无限 RPC。"""
    conv_mod.reset_cache()
    client = _unsettled_client(phase="running")
    panel = _branch_panel(client)
    for _ in range(12):
        view = _settled(panel)
    probes = len([c for c in client.calls if c[0] == "usage.query"])
    assert probes <= conv_mod.MAX_UPGRADE_TRIES + 1, probes
    assert len([c for c in client.calls if c[0] == "task.read"]) <= \
        conv_mod.MAX_UPGRADE_TRIES + 1
    assert view.totals is not None, "读到过的数不许因为收手而消失"


def test_the_final_read_after_settling_is_not_consumed_by_early_retries():
    """三审：phase 从 unsettled 变 settled（新事实）⇒ 必须允许那一次最终读取并升级。"""
    conv_mod.reset_cache()
    client = _unsettled_client(phase="running")
    panel = _branch_panel(client)
    for _ in range(conv_mod.MAX_UPGRADE_TRIES + 3):
        _settled(panel)                      # 把配额在 running 上耗光
    pre = len([c for c in client.calls if c[0] == "usage.query"])

    # 任务收口 + 投影可读（两个真实回合）
    client.children[0].phase = "settled"
    client.by_branch[("session:chzbranchde", "branch:chzbranchde")] = [
        _terminal("turn:z1", 1, _usage(_row(200, 20, 120))),
        _terminal("turn:z2", 2, _usage(_row(300, 30, 180)))]

    view = _settled(panel)
    assert len([c for c in client.calls if c[0] == "usage.query"]) >= pre, "要有一次新读"
    assert view.roles_latest_only == 0, "新事实到达后必须升级，不许被早期重试冻死"
    assert view.totals.input == 100 + 500, view.totals


def test_a_growing_projection_is_also_a_new_fact_worth_one_read():
    """新事件也算新事实：投影长长了就允许再读一次（不是按时间轮询）。"""
    conv_mod.reset_cache()
    client = _unsettled_client(phase="running")
    panel = _branch_panel(client)
    _settled(panel)
    before = len([c for c in client.calls if c[0] == "usage.query"])
    client.by_branch[("session:chzbranchde", "branch:chzbranchde")] = [
        _terminal("turn:z1", 1, _usage(_row(200, 20, 120)))]
    view = _settled(panel)
    assert view.roles_latest_only == 0, "投影有了真实回合就该升级"
    assert view.totals.input == 300, view.totals
    assert len([c for c in client.calls if c[0] == "usage.query"]) >= before
