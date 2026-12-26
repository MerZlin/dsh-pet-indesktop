# -*- coding: utf-8 -*-
"""Astra P1-02：本地的旧分支提示不许否决引擎已受理的新分支。

场景是真实的第二次撤回失败：引擎已经把第二次撤回提交到 C，侧车登记写盘失败，
重启之后本地仍记着上一次撤回留下的 B。下一轮提交由引擎按服务端当前头（C）受理；
界面不能再拿本地的 B 去过滤，否则 C 的正文与终态会被一起丢掉，面板永远停在忙碌，
而旧分支 B 的迟到帧又会在面板空下来之后改坏界面。

这里用真实的 `pet-harness`（脚本 provider）与真实面板跑完整链路，不 mock 投影。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_projection as projection_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import message_recall as recall_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_harness_queue_identity import history as history  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

#: 修前这一轮永远等不到收口；预算只决定"红得快不快"。
SETTLE_BUDGET_S = 25.0


def _pump(condition, budget: float = SETTLE_BUDGET_S) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


def _config(base: Path, *, workspace: Path, script: Path) -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", "allow")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    assert config.save() is True
    return config


def _drain(seconds: float = 0.6) -> None:
    """把撤回导致的排队重读（历史页 authoritative_change）跑完再发下一句。"""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def _settle(panel, label: str) -> None:
    assert _pump(lambda: not panel._busy), (
        f"{label} 没有收口（面板仍忙碌）：{panel.state_text()}")


def _last_anchor(lane) -> tuple[str, str]:
    """刚结束那一轮的 `(turnId, 锚点 eventId)`：直接读 canonical 信封。

    锚点只在该轮还是当前头时读得到（分支切走之后旧事件不在这一页里）。
    """
    assistant = lane.assistant()
    identity = assistant.identity(lane.harness_session_id())
    for event in reversed(tuple(assistant.client().projection(identity).events)):
        if str(getattr(event, "category", "")) != "user_intent":
            continue
        turn_id = str(getattr(event.identity, "turn_id", "") or "")
        anchor = str((getattr(event, "envelope", None) or {}).get("eventId") or "")
        assert turn_id and anchor, ("用户消息缺身份", turn_id, anchor)
        return turn_id, anchor
    raise AssertionError("当前分支投影里没有用户消息的锚点")


def test_recall_running_attachment_then_resend_on_fork(tmp_path, history):
    from pet.assistant import recall_action

    panel, lane, calls = history
    doc = tmp_path / 'a.txt'
    doc.write_text('sample', encoding='utf-8')
    assert panel.attachments.add_attachments([doc]) == [doc]
    panel.set_input_text('  hello  ')
    panel.send_message()
    assert _pump(lambda: lane.pending_question() is not None or not panel._busy)
    assert lane.pending_question() is not None, panel.state_text()
    turn = lane.turn
    bubble = next(b for b in reversed(panel._bubbles) if b.role == 'user')
    calls.clear()
    bubble.set_hovered(True)
    assert bubble.recall_action.mode() == recall_action.MODE_RUNNING
    assert not any(method == 'history.memorySources' for method, _ in calls)
    outcome = recall_action.perform(bubble)
    assert outcome.ok, outcome.reason
    # 撤回不再阻塞 GUI：身份复查/撤回/原话读取都在 worker 里做，点击返回时运行中那一轮已经
    # 被撤回的 cancel 收口（真实终态就在等待窗口内到）。先把面板收干净，再核对撤回结果；
    # 「旧分支迟到终态不写坏新分支」仍由下面的 on_terminal(cancelled) 段验证。
    _settle(panel, '撤回轮')
    cancelled = turn.view()
    assert cancelled is not None and cancelled.terminal_state == 'cancelled'
    assert lane.turn is None and panel._active_request_id is None
    assert panel.input_text() == '  hello  ' and list(panel.attachment_paths) == [doc]
    assert _pump(lambda: lane._history_pager._refresh is None)
    panel.send_message()
    new_turn = lane.turn
    assert new_turn and new_turn.identity.branch_id == outcome.branch_id, panel.state_text()
    lane.on_terminal(cancelled)
    assert lane.turn is new_turn and panel._busy and panel._active_request_id == new_turn.turn_id
    panel.stop_message()
    _settle(panel, '新轮')


def test_stale_local_branch_hint_cannot_veto_the_accepted_head(tmp_path, monkeypatch):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [
            {"text": "prefix answer", "finishReason": "stop"},
            {"text": "first answer", "finishReason": "stop"},
            {"text": "second answer", "finishReason": "stop"},
            {"text": "current head answer", "finishReason": "stop"},
        ])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        settles: list[str] = []
        real_settle = panel._settle_turn_job
        panel._settle_turn_job = lambda outcome, *a, **k: (
            settles.append(str(outcome)), real_settle(outcome, *a, **k))[1]
        try:
            # 0) 前缀轮：分支的第一个事件没法 fork（U4），所以先留一句在前头。
            panel.set_input_text("prefix turn")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None, "第一轮必须真的走 Harness"
            _settle(panel, "前缀轮")
            session = panel.current_session_id()

            # 1) 第一次撤回：引擎 fork 出 B，登记表写盘成功。
            fail_writes = {"on": False}
            panel.set_input_text("first turn")
            panel.send_message()
            _settle(panel, "第一轮")
            first_turn, first_anchor = _last_anchor(lane)
            first = recall_mod.recall_message(
                panel, turn_id=first_turn, anchor_event_id=first_anchor)
            assert first.restored, (first.status, first.reason)
            branch_b = first.branch_id
            assert branch_b and first.branch_record == "saved"
            assert recall_mod.current_branch(config, session) == branch_b
            _drain()

            # 2) 第二次撤回：引擎已经提交到 C，本地登记写盘失败（侧车写不进去）。
            real_write = recall_mod._write_table
            monkeypatch.setattr(
                recall_mod, "_write_table",
                lambda path, table: False if fail_writes["on"] else real_write(path, table))
            fail_writes["on"] = True
            panel.set_input_text("second turn")
            panel.send_message()
            _settle(panel, "第二轮")
            second_turn, second_anchor = _last_anchor(lane)
            second = recall_mod.recall_message(
                panel, turn_id=second_turn, anchor_event_id=second_anchor)
            assert second.restored, (second.status, second.reason)
            branch_c = second.branch_id
            assert branch_c and branch_c != branch_b
            assert second.status == recall_mod.STATUS_RESTORED_UNSAVED
            persisted = json.loads(
                Path(recall_mod._branches_path(config)).read_text(encoding="utf-8"))
            assert persisted[recall_mod._branch_key(session)]["branchId"] == branch_b, (
                "写盘失败时盘上仍是上一次的 B，不能出现 C")
            _drain()

            # 3) 重启：内存丢了，盘上还是第一次撤回写进去的 B；引擎那头已经是 C。
            fail_writes["on"] = False
            recall_mod.reset_memory()
            assert recall_mod.current_branch(config, session) == branch_b, (
                "修前提示：重启后本地仍记着上一次撤回的 B")

            # 4) 下一轮由引擎按服务端当前头 C 受理，正文与终态必须结算一次。
            settled = lambda: [item for item in settles if item != "cancelled"]
            settled_before = len(settled())
            panel.set_input_text("third turn")
            panel.send_message()
            assert _pump(lambda: not panel._busy), (
                "引擎已受理 C，面板却没等到这一轮收口（本地 B 把 C 的终态丢了）："
                f"{panel.state_text()}")
            assert len(settled()) == settled_before + 1, (
                f"这一轮的终态必须恰好结算一次：{settles!r}")
            assert panel._bubbles and "current head answer" in panel._bubbles[-1].text(), (
                panel._bubbles[-1].text() if panel._bubbles else "<没有气泡>")
            assert lane.turn is None
            assert recall_mod.current_branch(config, session) == branch_c, (
                "已受理回合的分支应当成为界面归属（服务端当前头），而不是本地的旧提示")

            # 5) 旧分支 B 的迟到帧（真实的 B 投影）不许再改界面。
            state_before = panel.state_text()
            text_before = panel._bubbles[-1].text()
            assistant = lane.assistant()
            stale = projection_mod.HarnessProjection(assistant.client().projection(
                assistant.identity(session, branch_id=branch_b))).snapshot()
            assert stale.branch_id == branch_b
            assert lane._view_belongs_elsewhere(stale), "旧分支 B 的迟到帧必须判为异地帧"
            lane.on_view(stale)
            lane.on_terminal(stale)
            _pump_deferred()
            assert panel._bubbles[-1].text() == text_before
            assert panel.state_text() == state_before
            assert not panel._busy
            assert len(settled()) == settled_before + 1, (
                f"B 的迟到终态不许再结算一次：{settles!r}")
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()
            recall_mod.reset_memory()
