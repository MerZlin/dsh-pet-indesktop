# -*- coding: utf-8 -*-
"""C08：用量刷新不许在调用线程同步查子任务/用量。

冷缓存下的 `task.list` / `task.read` / `usage.query` 都要挪出调用线程，且迟到结果按
代次丢弃；主脑用量（同一份投影）仍立刻可用，未知的子任务用量显示「未提供」不阻塞。
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from pet.assistant import conversation_usage as conv_mod
from pet.harness_client import HarnessTimeout, SessionIdentity


def _row(input_tokens: int, output_tokens: int, cached: int | None):
    row = {
        "requestId": f"req-{input_tokens}-{output_tokens}",
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "usageSource": "provider_reported",
    }
    if cached is not None:
        row["cachedInputTokens"] = cached
    return row


def _usage(*rows):
    return {"requests": [dict(row) for row in rows], "usageComplete": True,
            "truncated": False}


def _terminal(turn_id: str, sequence: int, usage):
    return SimpleNamespace(
        category="turn_terminal",
        identity=SimpleNamespace(turn_id=turn_id),
        sequence=sequence,
        payload={"terminalState": "completed", "usage": usage},
    )


def _parent_events(count: int = 7):
    return [
        _terminal(f"turn:{index}", index, _usage(_row(100, 10, 50)))
        for index in range(1, count + 1)
    ]


class _FakeChild:
    def __init__(self, task_id: str):
        self.task_id = task_id
        self.phase = "settled"
        self.role_name = "力工"
        self.execution_model_id = "model:child"


class _SlowClient:
    profile_id = "profile:test"
    backend_id = "backend:test"
    failure = None
    connection_usable = True

    def __init__(self, *, delay: float = 0.0, fault: BaseException | None = None,
                 children=(), events=None, child_input: int = 300):
        self.delay = delay
        self.fault = fault
        self.children = list(children)
        self.events = list(events or ())
        self.child_input = child_input
        self.calls: list[tuple[str, int]] = []

    def _record(self, name: str):
        self.calls.append((name, threading.get_ident()))
        if self.delay:
            time.sleep(self.delay)
        if self.fault is not None:
            raise self.fault

    def projection(self, identity):
        if str(identity.session_id).startswith("session:parent"):
            return SimpleNamespace(events=tuple(self.events))
        return SimpleNamespace(events=())

    def list_tasks(self, identity, *, turn_id=""):
        self._record("task.list")
        return SimpleNamespace(children=tuple(self.children))

    def read_child(self, identity, task_id, *, turn_id=""):
        self._record("task.read")
        return SimpleNamespace(child_identity=("session:child1", "branch:child1"))

    def usage(self, identity, *, turn_id=None, limit_rows=64):
        self._record("usage.query")
        return SimpleNamespace(
            requests=tuple(_usage(_row(self.child_input, 30, 150))["requests"]),
            usage_complete=True, missing_request_ids=(), truncated=False,
        )


def _panel(client):
    assistant = SimpleNamespace(
        _client=client,
        client=lambda: client,
        identity=lambda session_id: SimpleNamespace(session_id=session_id,
                                                    branch_id="branch:main"),
    )
    lane = SimpleNamespace(
        _assistant=assistant,
        harness_session_id=lambda: "session:parent:one",
        turn=SimpleNamespace(client=client,
                             identity=SimpleNamespace(session_id="session:parent:one",
                                                      branch_id="branch:main")),
        _selected_branch=lambda _session: "branch:main",
    )
    return SimpleNamespace(_harness_lane=lane, config=None)


@pytest.mark.parametrize("fault", [None, HarnessTimeout("task.list timed out")],
                         ids=["slow", "timeout"])
def test_cold_child_refresh_never_blocks_the_calling_thread(fault):
    conv_mod.reset_cache()
    client = _SlowClient(delay=0.15, fault=fault, events=_parent_events(7))
    panel = _panel(client)

    start = time.perf_counter()
    view = conv_mod.snapshot(panel)
    elapsed = time.perf_counter() - start
    calling = threading.get_ident()

    assert elapsed < 0.30, f"冷缓存 snapshot 仍在调用线程等子任务 RPC：{elapsed:.3f}s"
    assert [thread for name, thread in client.calls if thread == calling] == []
    # 主脑 7 轮（每轮 110）立刻可见；子任务未知不能变成 0
    assert view.totals is not None and view.totals.input == 700
    assert "770 tokens" in view.text(), view.text()
    assert "未提供" in view.text(), view.text()
    conv_mod.reset_cache()


def test_cold_child_read_and_usage_do_not_block_the_calling_thread():
    conv_mod.reset_cache()
    client = _SlowClient(delay=0.20, children=[_FakeChild("task:1")],
                         events=_parent_events(1))
    panel = _panel(client)

    start = time.perf_counter()
    view = conv_mod.snapshot(panel)
    elapsed = time.perf_counter() - start
    calling = threading.get_ident()

    assert elapsed < 0.30, f"child read/usage 仍在调用线程：{elapsed:.3f}s"
    assert [thread for name, thread in client.calls if thread == calling] == []
    assert view.totals is not None and view.totals.input == 100
    conv_mod.reset_cache()


def _wait_idle(timeout: float = 6.0):
    deadline = time.monotonic() + timeout
    while not conv_mod._background_idle():
        if time.monotonic() > deadline:
            raise AssertionError("后台用量刷新没有收口")
        time.sleep(0.005)


def test_a_late_result_from_a_reset_cache_is_dropped():
    conv_mod.reset_cache()
    old = _SlowClient(delay=0.10, children=[_FakeChild("task:1")],
                      events=_parent_events(1), child_input=999)
    conv_mod.snapshot(_panel(old))
    deadline = time.monotonic() + 2.0
    while len(old.calls) < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert old.calls, "旧代次的后台刷新没有起来"

    conv_mod.reset_cache()
    new = _SlowClient(delay=0.0, children=[_FakeChild("task:1")],
                      events=_parent_events(1), child_input=50)
    conv_mod.snapshot(_panel(new))
    _wait_idle()
    fresh = conv_mod.snapshot(_panel(new), schedule=False)
    assert fresh.totals.input == 150, fresh.totals

    deadline = time.monotonic() + 2.0
    while len(old.calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.005)
    time.sleep(0.15)
    again = conv_mod.snapshot(_panel(new), schedule=False)
    assert again.totals.input == 150, f"旧代次结果写回了新缓存：{again.totals}"
    conv_mod.reset_cache()


class _TwoSessionClient:
    profile_id = "profile:test"
    backend_id = "backend:test"
    failure = None
    connection_usable = True

    def __init__(self, events, children, usage_by_session, delays=None):
        self.events = dict(events)
        self.children = dict(children)
        self.usage_by_session = dict(usage_by_session)
        self.delays = dict(delays or {})
        self.calls: list[tuple[str, str, int]] = []

    def _record(self, name, session):
        self.calls.append((name, session, threading.get_ident()))
        delay = self.delays.get(session, 0.0)
        if delay:
            time.sleep(delay)

    def projection(self, identity):
        return SimpleNamespace(events=tuple(self.events.get(identity.session_id, ())))

    def list_tasks(self, identity, *, turn_id=""):
        self._record("task.list", identity.session_id)
        parent = identity.session_id.rsplit(":", 1)[-1]
        return SimpleNamespace(children=tuple(self.children.get(parent, ())))

    def read_child(self, identity, task_id, *, turn_id=""):
        self._record("task.read", identity.session_id)
        parent = identity.session_id.rsplit(":", 1)[-1]
        suffix = task_id.rsplit(":", 1)[-1]
        return SimpleNamespace(
            child_identity=(f"session:child{parent}{suffix}", f"branch:child{parent}{suffix}"))

    def usage(self, identity, *, turn_id=None, limit_rows=64):
        self._record("usage.query", identity.session_id)
        usage = self.usage_by_session.get(identity.session_id)
        if usage is None:
            raise RuntimeError("没有终态")
        return SimpleNamespace(
            requests=tuple(usage["requests"]), usage_complete=True,
            missing_request_ids=(), truncated=False,
        )


def _identity_panel(client, session):
    identity = SessionIdentity(profile_id="profile:test", backend_id="backend:test",
                               session_id=session, branch_id="branch:main")
    assistant = SimpleNamespace(
        _client=client,
        client=lambda: client,
        _history_identity=lambda _session, client=None, branch_id="branch:main": identity,
    )
    lane = SimpleNamespace(_assistant=assistant, harness_session_id=lambda: session)
    return SimpleNamespace(_harness_lane=lane, config=None)


def test_concurrent_a_b_child_refreshes_keep_their_own_ledgers():
    conv_mod.reset_cache()
    client = _TwoSessionClient(
        events={"session:a": _parent_events(1)[0:1],
                "session:b": [_terminal("turn:b", 1, _usage(_row(200, 20, 100)))]},
        children={"a": [_FakeChild("task:1")]},
        usage_by_session={"session:childa1": _usage(_row(500, 50, 200)),
                          "session:childb1": _usage(_row(7, 1, 0))},
        delays={"session:a": 0.12},
    )
    panel_a = _identity_panel(client, "session:a")
    panel_b = _identity_panel(client, "session:b")
    view_a = conv_mod.snapshot(panel_a)
    view_b = conv_mod.snapshot(panel_b)
    assert view_a.totals.input == 100 and view_b.totals.input == 200
    _wait_idle()
    settled_a = conv_mod.snapshot(panel_a, schedule=False)
    settled_b = conv_mod.snapshot(panel_b, schedule=False)
    assert settled_a.totals.input == 600, settled_a.totals
    assert settled_b.totals.input == 200, settled_b.totals
    assert all(thread != threading.get_ident() for _, _, thread in client.calls)
    conv_mod.reset_cache()
