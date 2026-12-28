# -*- coding: utf-8 -*-
"""面板的 lane 真的把"这一轮"交出去了——按**归属**交，不按进程广播。

三条判据（Sol2625 复现后重写）：

1. **只认回执里的真实 id。** Harness 自己铸 `turn:…`（`pet-harness/src/lib.rs::start_turn`），
   审计 `memory_injected` 写的就是它；lane 里那个 `uuid4().hex` 只是账本标签，拿它去查
   永远查不到，还会被读成"本轮没有注入"。
2. **历史打开也精确选中那一轮**：id 取 durable 历史里这一轮自己的 `turnId`。
3. **零活页面 / 关着的页面都不查库**：身份只存在**这一面板**的 lane 上，SQL 只在
   记忆页真的画的时候发生。终态时对**本面板那一页**发一次可见通知（不是轮询、不是广播）。

页面那一侧的隔离（同 store 两窗口不串、不同 store 各查各的、终态只结束自己那一轮）在
`tests/test_assistant_memory_scope_ownership.py`；这里只钉"lane 交出去的到底是什么"。
"""
from __future__ import annotations

import dataclasses
import os
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_sessions as sessions_mod  # noqa: E402
from pet.assistant import memory_page as page_mod  # noqa: E402
from tests.test_assistant_harness_attachments import _DoneView, _release, _send  # noqa: E402

#: 进程内那个 QApplication 必须由模块强引用（临时对象会被 GC，控件跟着失效）。
_APP: list = []


def _ensure_app():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not _APP:
        _APP.append(app)
    return _APP[0]


@pytest.fixture(autouse=True)
def _qt_app():
    _ensure_app()
    yield


class _EmptyStore:
    """记忆服务的最小面：这一页只需要"什么都没有"（不真的连 Harness）。"""

    instance_facts = None

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params=None):
        self.calls.append((method, dict(params or {})))
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceId": "ws:one",
                    "workspaceRoot": ""}
        if method == "memory.query":
            return {"kind": "memoryQuery", "entries": [], "truncated": 0, "scopes": []}
        raise AssertionError(f"记忆页不该发 {method}")


class _Source:
    """`turn_source` 的最小面（面板 lane 的替身：只回答"这一面板此刻是哪一轮"）。"""

    def __init__(self, session_id="", turn_id="", *, finished=False):
        self.ctx = page_mod.TurnContext.of(session_id, turn_id)
        self.finished = bool(finished)
        self.reads = 0

    def turn_context(self):
        self.reads += 1
        return dataclasses.replace(self.ctx, finished=self.finished)


def _attach_history(monkeypatch, fake, panel, expected_session, events):
    canonical = types.SimpleNamespace(
        recent_events=lambda limit: events[-limit:],
        high_watermark=events[-1].sequence if events else 0,
    )

    def attach_turn(session_id, *, timeout, recent_events):
        assert session_id == expected_session
        assert recent_events == sessions_mod.RECENT_HISTORY_EVENTS
        return types.SimpleNamespace(
            canonical=lambda: canonical, view=lambda: types.SimpleNamespace(summary=""),
            client=None, identity=None,
        )

    monkeypatch.setattr(fake, "attach_turn", attach_turn, raising=False)
    monkeypatch.setattr(fake, "config", panel.config, raising=False)


def _history_event(sequence, turn_id, text):
    return types.SimpleNamespace(
        sequence=sequence, identity=types.SimpleNamespace(turn_id=turn_id),
        category="user_intent", payload={"text": text},
    )

class _TerminalView(_DoneView):
    """`_DoneView` + `terminalPayload.turnId`：终态属于哪一轮只有这一个真值来源。

    走 `_DoneView` 子类而不是另造一个视图：`on_terminal` 的其余收口路径也要能跑通，
    否则"终态通知"就成了在假对象上调一个方法。

    2026-11-23：补上 `session_id` / `branch_id`。`on_terminal` 的迟到视图守卫
    （`_view_belongs_elsewhere`：会话身份核不准就不猜）在这份用例之后才加，所以旧替身
    没有这两格——于是帧被**正确地**当成"别人家的"丢掉，而用例把它误读成"终态没落上"。
    真实投影一定带会话身份，替身也照真实接口给。
    """

    def __init__(self, turn_id, session_id="", branch_id=""):
        super().__init__()
        self.session_id = str(session_id or "")
        self.branch_id = str(branch_id or "")
        self.projection = types.SimpleNamespace(
            terminal_payload={"turnId": str(turn_id)} if turn_id else None)


def _with_receipt(fake, *, turn_id: str, online_session: str = "") -> None:
    """让替身的这一轮带上**只有真回执才有**的两格：线上 sessionId + 真实 turnId。"""
    real = fake.submit_turn

    def submit_turn(text, **kwargs):
        turn = real(text, **kwargs)
        turn.identity = types.SimpleNamespace(
            profile_id="profile:local", backend_id="backend:local-harness", branch_id="branch:main",
            session_id=online_session or session_mod.session_token(
                kwargs.get("session_id") or ""))
        turn.harness_turn_id = str(turn_id)
        return turn

    fake.submit_turn = submit_turn


def _counting_reads(monkeypatch):
    reads: list = []
    original = page_mod.read_injected

    def counting(*args, **kwargs):
        reads.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(page_mod, "read_injected", counting)
    return reads


def _page(turn_source=None, *, tmp_path=None):
    return page_mod.MemoryPage(
        _EmptyStore(), store_root=str(tmp_path / "no-such-store") if tmp_path else "",
        turn_source=turn_source)


# ---------------------------------------------------------------------------
# 1. 提交成功：认回执里的真实 turnId（不是本地那个 uuid 标签）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 2. 历史打开：选中那一轮自己的 turnId，不是"最近一条审计"
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. 零活页面 / 关着的页面：一次 SQL 都不发
# ---------------------------------------------------------------------------


def test_a_page_reads_once_per_turn_and_never_on_a_bare_repaint(tmp_path, monkeypatch):
    """开页读一次、同一个回合重画不再读、换一轮才再读一次。

    计数器必须在**构造之前**装：`MemoryWidget.__init__` 里的 `load()+refresh()` 就是
    "开页即读"那一次，装晚了会把那次缓存当成"没读"（Sol2633 之后主控复跑踩到的正是这个）。
    """
    reads = _counting_reads(monkeypatch)
    source = _Source("session:a", "turn:a-1")
    widget = page_mod.MemoryWidget(_page(source, tmp_path=tmp_path))
    try:
        assert widget.wait_for_idle(5.0), widget.pending_text()
        assert len(reads) == 1, f"开页应当按需读一次：{reads}"
        assert widget.rows_list.count() == 0
        assert "本轮记忆使用记录暂不可读取" in widget.turn_audit.text()

        widget.widget.show()
        widget.refresh()
        assert widget.wait_for_idle(5.0), widget.pending_text()
        assert len(reads) == 1, f"同一个回合重画却读了一次：{reads}"

        widget.refresh()
        assert widget.wait_for_idle(5.0), widget.pending_text()
        assert len(reads) == 1, "同一个回合重画又读了一次（缓存没生效）"

        source.ctx = page_mod.TurnContext.of("session:a", "turn:a-2")
        widget.refresh()
        assert widget.wait_for_idle(5.0), widget.pending_text()
        assert len(reads) == 2, f"换了回合却没重读：{reads}"
        assert widget.page.turn_context().turn_id == "turn:a-2"

        widget.refresh()
        assert widget.wait_for_idle(5.0), widget.pending_text()
        assert len(reads) == 2, "换过之后同一个回合又读了一次（缓存没生效）"
    finally:
        widget.widget.deleteLater()


def test_a_page_built_later_still_selects_that_turn(tmp_path):
    """"先发过几轮、之后才点开设置"：建页时从**自己的**来源拉到那一轮。"""
    source = _Source("session:later", "turn:later-3")
    widget = page_mod.MemoryWidget(_page(source, tmp_path=tmp_path))
    try:
        noted = widget.page.turn_context()
        assert (noted.session_id, noted.turn_id) == ("session:later", "turn:later-3"), noted
    finally:
        widget.widget.deleteLater()


# ---------------------------------------------------------------------------
# 4. 终态：只结束自己那一轮，一次通知，零查询
# ---------------------------------------------------------------------------
