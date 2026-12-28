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


def panel_mod_usage():
    """面板那一格走的旧引擎模块（懒加载代理背后的真模块）。"""
    import sys

    return sys.modules["pet.assistant.usage"]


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
