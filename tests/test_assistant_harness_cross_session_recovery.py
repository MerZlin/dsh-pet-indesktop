# -*- coding: utf-8 -*-
"""Astra P1-01：切换会话后旧恢复卡/预算卡不能再把上一会话的原话提交到新会话。

回归走真实公共缝：真 AssistantPanel + 真 `pet-harness`（脚本 provider，无真实模型/
凭据）+ 真卡片控件与 Qt 事件循环。A 的纯文本轮失败或预算耗尽后，分别通过
`select_session`（打开有历史的 B）、`new_session`、`clear_current_conversation`
切走；旧卡的按钮（含已排队到事件循环里的旧回调）一个都不许提交，B 的正文/输入/
历史保持不变。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_sessions as sessions_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import HarnessClient  # noqa: E402
from scripts.bench_session_open import body, events, seed_store  # noqa: E402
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

B_SIZE = 32
B_SESSION = f"session:bench-{B_SIZE}"
A_TEXT = "只有 A 才会说的原话，绝不能发给 B"
B_INPUT = "B 输入框里正在写的话"


def _pump(condition, budget: float = 120.0) -> bool:
    import time

    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


def _config(base: Path, *, workspace: Path, script: Path, extra: dict) -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", "allow")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("assistant_harness_verify", "off")
    for key, value in extra.items():
        config.set(key, value)
    assert config.save() is True
    return config


def _budget_script(workspace: Path, requests: int = 6) -> list[dict]:
    turns = []
    for index in range(requests):
        note = workspace / f"note-{index:02d}.txt"
        note.write_text(f"panel truth {index}", encoding="utf-8")
        turns.append({"toolCalls": [{"name": "fs.read", "arguments": {
            "path": str(note).replace("\\", "/")}}], "finishReason": "tool_use"})
    turns.append({"text": "预算用完了，先把做到的说到这里。", "finishReason": "stop"})
    return turns


def _failure_script(workspace: Path) -> list[dict]:
    target = workspace / "never-verified.txt"
    return [
        {"toolCalls": [{"name": "fs.write", "arguments": {
            "path": str(target).replace("\\", "/"), "content": "written but unverified"}}],
         "finishReason": "tool_use"},
        {"text": "wrote it", "finishReason": "stop"},
    ]


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def _old_cards_and_buttons(lane, terminal: str):
    cards = []
    buttons = []
    if lane._recovery_card is not None:
        card = lane._recovery_card
        cards.append(card)
        buttons += [("recovery_continue", card.continue_button),
                    ("recovery_retry", card.retry_button)]
    if lane._top_up_card is not None:
        card = lane._top_up_card
        cards.append(card)
        buttons += [("topup_action", card.action_button),
                    ("topup_keep", card.keep_button)]
    if terminal == "failed":
        assert lane._recovery_card is not None, "失败之后没有恢复卡"
    else:
        assert lane._top_up_card is not None, "预算耗尽之后没有预算卡"
        assert any(name == "topup_keep" for name, _button in buttons)
    return cards, buttons


def _queue_old_click(name: str, button, fired: list) -> None:
    def click():
        if isValid(button):
            fired.append(name)
            button.click()

    QTimer.singleShot(0, click)


@pytest.mark.parametrize("terminal", ["failed", "budget"])
@pytest.mark.parametrize("switch", ["open_b", "new", "clear"])
def test_old_turn_cards_cannot_submit_after_context_switch(
        tmp_path, monkeypatch, terminal, switch):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        if terminal == "failed":
            script = write_script(tmp_path, _failure_script(workspace))
            extra = {"assistant_harness_verify": json.dumps(["cmd", "/c", "exit", "1"])}
        else:
            script = write_script(tmp_path, _budget_script(workspace))
            extra = {"assistant_harness_args": "--max-requests 6"}
        config = _config(tmp_path / "config-root", workspace=workspace,
                         script=script, extra=extra)
        root = config.get("assistant_harness_root")
        with HarnessClient.open_stdio(
            root, binary=str(HARNESS_BINARY), script=str(script), workspace=str(workspace)
        ):
            pass
        seed_store(Path(root), list(events(B_SIZE)))
        sessions_mod.note_session(config, B_SESSION, title="B 的历史")
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text(A_TEXT)
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            assert _pump(lambda: not panel._busy), f"A 没有收口：{panel.state_text()}"
            view = lane.last_view
            assert view is not None
            expected = "failed" if terminal == "failed" else "budget_exhausted"
            assert view.terminal_state == expected, view.terminal_state
            assert _pump(lambda: (lane._recovery_card is not None
                                  if terminal == "failed" else lane._top_up_card is not None)), (
                "出口卡没有出现")

            cards, targets = _old_cards_and_buttons(lane, terminal)
            a_session = lane.harness_session_id()
            queued_name, queued_button = next(
                (item for item in targets if item[0] == (
                    "topup_keep" if terminal == "budget" else "recovery_retry")),
                targets[0])
            queued_fired = []
            _queue_old_click(queued_name, queued_button, queued_fired)
            queued_action_fired = []
            old_action = (lane.retry_turn if terminal == "failed"
                          else lane.keep_without_budget)

            def queued_old_action():
                queued_action_fired.append(queued_name)
                old_action()

            QTimer.singleShot(0, queued_old_action)
            old_origin = lane._context_token()

            submitted = []

            def unexpected_submit(_self, *args, **kwargs):
                submitted.append({
                    "session_id": kwargs.get("session_id"),
                    "text": args[0] if args else kwargs.get("text"),
                })
                raise AssertionError("旧卡回调在切换上下文后仍试图提交")

            monkeypatch.setattr(session_mod.HarnessAssistant, "submit_turn",
                                unexpected_submit)

            if switch == "open_b":
                assert panel.select_session(B_SESSION), "打不开 B"
            elif switch == "new":
                panel.new_session()
            else:
                said = panel.clear_current_conversation()
                assert "没有清空" not in said, said

            if switch == "open_b":
                texts = [bubble.text() for bubble in panel._bubbles]
                assert body(B_SIZE // 4, "提问") in texts
                assert body(B_SIZE // 4, "回答") in texts
            still_valid = all(isValid(button) for _name, button in targets)
            # P1-01（FIX-CROSS-SESSION-RECOVERY-20261214）：切离统一入口就摘除并
            # deleteLater 旧卡；切换内的 Qt 事件循环是否已派发 DeferredDelete 只是时序，
            # open_b/new/clear 都可能在返回前失效。旧卡最终销毁与任何存活旧按钮/排队
            # 回调都不能提交的断言仍在下面完整保留。
            panel.set_input_text(B_INPUT)
            before_body = [bubble.text() for bubble in panel._bubbles]
            before_input = panel.input_text()
            before_history = tuple(
                (turn.turn_id, turn.user_text, turn.assistant_text) for turn in lane.history)
            before_state = panel.state_text()
            assert before_state not in ("正在重试…", "正在接着做…", lane_mod.STALE_DISPATCH_STATE_TEXT)

            # 事件循环里已排队的旧回调 + 旧卡上其余按钮（在 deleteLater 真正派发前）
            app.processEvents()
            for _name, button in targets:
                if isValid(button):
                    button.click()
            _pump_deferred()
            app.processEvents()

            if still_valid:
                assert queued_fired == [queued_name], "已排队的旧回调没有真的执行"
            assert queued_action_fired == [queued_name], "排队的旧动作没有真的执行"
            assert lane.retry_turn() is False
            assert lane.continue_turn() is False
            assert lane.keep_without_budget() is False
            assert lane.grant_budget_top_up() is False
            assert not lane._context_matches(old_origin)
            assert not panel._busy and panel._active_request_id is None, panel.state_text()
            assert panel.state_text() == before_state
            assert lane._dispatch(object(), A_TEXT, context_origin=old_origin) is False
            assert submitted == [], f"旧回调把 {submitted} 提交到了切换后的上下文"
            assert all(call.get("text") != A_TEXT for call in submitted)
            assert all(call.get("session_id") != B_SESSION for call in submitted)
            assert lane._recovery_card is None and lane._top_up_card is None
            assert lane._reconcile_card is None
            assert lane._last is None
            assert lane.last_view is None or lane.last_view.session_id != a_session
            for card in cards:
                if isValid(card):
                    QCoreApplication.sendPostedEvents(card, QEvent.Type.DeferredDelete)
                assert not isValid(card), "旧卡没有销毁"
            assert [bubble.text() for bubble in panel._bubbles] == before_body
            assert panel.input_text() == before_input
            assert tuple(
                (turn.turn_id, turn.user_text, turn.assistant_text)
                for turn in lane.history) == before_history
            assert panel.state_text() == before_state
        finally:
            _release(panel)
