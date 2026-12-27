# -*- coding: utf-8 -*-
"""P1-2：计划模式**接上界面**（`/plan` 命令 + 细头态标 + 消息流里的计划卡）。

内核（`pet/assistant/plan_mode.py`）上一批已经交付，但界面上一点都看不到、也进不去。
本文件钉的是"看见"和"进得去"这五条红线：

1. `/plan` 能进能出，**退出之后执行侧工具真的恢复正常**（同一条工具路径、真的落盘）；
2. `awaiting_approval` 态下点「开始执行」才真的变成 `executing`；**不点就不执行**
   （同一条写工具路径在点之前仍被拒、点之后才落地）；
3. 「放弃」之后这份计划**不可被执行**（`approve` 被状态机拒绝，`can_execute_plan` 为假）；
4. `planning` 态下写文件被拒，**拒绝原因出现在对话流里**（是人话，不是英文原因码）——
   这条走真实链路：`ToolRegistry.run_stream` 的进度事件 → `agent_progress` 旁白 →
   面板 `_on_activity` → 步骤行；
5. 态标三态**互斥**、`off` 不显示；计划卡的三个动作是**真的改状态机**，不是假按钮。

另外两条纪律：不影响既有十一条斜杠命令（`/undo` 在内，用例在
`test_assistant_slash_ui.py` / `test_assistant_slash_commands.py`），以及计划卡在
重开面板之后仍然按磁盘事实显示（状态只存在那一个 JSON 里）。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import activity_lines  # noqa: E402
from pet.assistant import plan_mode as pm  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.chat import agent_progress as ap  # noqa: E402
from pet.chat import agent_tools as at  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _reopen,
    _send,
)

app = QApplication.instance() or QApplication([])

STEPS = ("读一遍现有实现", "把状态机写成纯函数", "补用例并跑通")


# ------------------------------------------------------------------ 夹具
def _tools_ready(tmp_path, cfg):
    """把写能力真的打开（否则 `fs_write` 根本没被挂上，测得就是"未知工具"）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_fs_roots", str(workspace))
    cfg.set("chat_memory_enabled", False)
    cfg.set("chat_auto_compact", False)
    return workspace


def _registry(cfg, session_id):
    """真实的工具注册表 + 真实闸门（与 `turn.prepare_turn` 交给运行环境的同一份）。"""
    runtime = at.build_agent_runtime(
        cfg, "", turn="plan-ui", session=session_id,
        plan_mode_gate=pm.readonly_gate(cfg, session_id))
    assert runtime is not None, "工具没挂上：先看 `_tools_ready` 的四个键"
    return at.agent_registry(runtime)


def _write(cfg, session_id, name="notes.txt"):
    return _registry(cfg, session_id).run(
        "fs_write", {"path": name, "content": "写进去了"})


def _awaiting(panel, cfg):
    """把状态机推到 `awaiting_approval`（= 模型刚 `submit_plan` 完的那一刻）。"""
    sid = panel.current_session_id()
    pm.enter(cfg, sid, goal="把笔记整理成一份清单")
    pm.submit(cfg, sid, STEPS)
    panel._refresh_plan_ui()
    return sid


def _command(panel, text: str) -> None:
    """走**真实**的输入框命令通道（`send_message` → `_handle_command_text`）。"""
    panel.set_input_text(text)
    panel.send_message()
    app.processEvents()


# ------------------------------------------------------------------ 1. /plan 能进能出
def test_slash_plan_enters_and_leaves_and_the_gate_follows(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    workspace = _tools_ready(tmp_path, cfg)
    try:
        sid = panel.current_session_id()
        assert panel.plan_state() == pm.STATE_OFF
        assert _write(cfg, sid).ok is True, "没有计划模式时写能力就是用户自己的开关"
        (workspace / "notes.txt").unlink()

        _command(panel, "/plan")
        assert panel.plan_state() == pm.STATE_PLANNING
        assert service.sent == [], "/plan 是本地命令，一句都不许发给模型"
        denied = _write(cfg, sid)
        assert denied.ok is False
        assert denied.code == pm.CODE_READONLY
        assert not (workspace / "notes.txt").exists(), "规划态一个字节都不许动"

        # 再打一次就是"出"：off，工具恢复
        _command(panel, "/plan")
        assert panel.plan_state() == pm.STATE_OFF
        assert _write(cfg, sid).ok is True, "退出计划模式之后写能力必须回到用户开关"
        assert (workspace / "notes.txt").exists()
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_plan_command_refuses_while_a_turn_is_running(tmp_path):
    """忙时不许切模式：那会把"这一轮已经建好的闸门"与界面说的状态撕成两半。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        _send(panel, service, "先随便说一句")
        assert panel._busy is True
        _command(panel, "/plan")
        assert panel.plan_state() == pm.STATE_OFF
        assert "还在跑" in panel.state_text(), panel.state_text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 2. 态标
def test_the_badge_shows_one_state_at_a_time_and_nothing_when_off(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        sid = panel.current_session_id()
        panel.refresh_status()
        assert panel.plan_badge().isHidden(), "off 态不显示态标"
        assert panel.plan_badge_text() == ""

        pm.enter(cfg, sid)
        panel._refresh_plan_ui()
        assert not panel.plan_badge().isHidden()
        assert panel.plan_badge_text() == f"计划模式 · {pm.STATE_LABELS[pm.STATE_PLANNING]}"
        assert panel.plan_badge().property("state") == pm.STATE_PLANNING

        pm.submit(cfg, sid, STEPS)
        panel._refresh_plan_ui()
        text = panel.plan_badge_text()
        assert pm.STATE_LABELS[pm.STATE_AWAITING_APPROVAL] in text
        assert pm.STATE_LABELS[pm.STATE_PLANNING] not in text, "三态互斥：一条都不许漏"
        assert panel.plan_badge().property("state") == pm.STATE_AWAITING_APPROVAL

        pm.approve(cfg, sid)
        panel._refresh_plan_ui()
        text = panel.plan_badge_text()
        assert pm.STATE_LABELS[pm.STATE_EXECUTING] in text
        assert pm.STATE_LABELS[pm.STATE_AWAITING_APPROVAL] not in text
        assert pm.STATE_LABELS[pm.STATE_PLANNING] not in text
        assert panel.plan_badge().property("state") == pm.STATE_EXECUTING

        pm.leave(cfg, sid)
        panel._refresh_plan_ui()
        assert panel.plan_badge().isHidden(), "off 之后态标必须收起来"
        assert panel.plan_badge_text() == ""
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_badge_click_toggles_the_mode(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.refresh_status()
        panel.plan_badge().click()
        app.processEvents()
        assert panel.plan_state() == pm.STATE_PLANNING
        panel.plan_badge().click()
        app.processEvents()
        assert panel.plan_state() == pm.STATE_OFF
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 3. 计划卡
def test_the_card_lists_every_step_and_offers_three_actions(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        _awaiting(panel, cfg)
        card = panel.plan_card()
        assert card is not None and not card.isHidden(), "等批准时计划卡要在消息流里"
        text = card.text()
        for index, step in enumerate(STEPS, start=1):
            assert step in text, f"计划卡漏了第 {index} 步"
        assert "把笔记整理成一份清单" in text, "目标要读得到"
        assert pm.STATUS_LABELS[pm.STATUS_DRAFT] in text
        assert card.approve_button.text() == "开始执行"
        assert card.revise_button.text() == "改一改"
        assert card.void_button.text() == "放弃"
        assert card.approve_button.isEnabled()
        assert card.approve_button.isHidden() is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_starting_execution_only_happens_when_the_button_is_clicked(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    workspace = _tools_ready(tmp_path, cfg)
    try:
        sid = _awaiting(panel, cfg)
        assert pm.snapshot(cfg, sid).state == pm.STATE_AWAITING_APPROVAL
        assert _write(cfg, sid).ok is False, "还没点，就不许执行"
        assert not (workspace / "notes.txt").exists()

        card = panel.plan_card()
        card.approve_button.click()
        app.processEvents()

        snapshot = pm.snapshot(cfg, sid)
        assert snapshot.state == pm.STATE_EXECUTING
        assert snapshot.status == pm.STATUS_APPROVED
        assert snapshot.can_execute_plan is True
        assert _write(cfg, sid).ok is True, "批准之后才放行"
        assert (workspace / "notes.txt").exists()
        # 卡上的事实跟着状态走（不是停在旧文案上）
        assert panel.plan_card() is card
        assert pm.STATE_LABELS[pm.STATE_EXECUTING] in panel.plan_badge_text()
        assert card.approve_button.isEnabled() is False, "已经批准过，不再给第二次批准"
        assert pm.STATE_LABELS[pm.STATE_EXECUTING] in card.text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_revise_sends_the_plan_back_to_the_composer_and_locks_again(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    workspace = _tools_ready(tmp_path, cfg)
    try:
        sid = _awaiting(panel, cfg)
        panel.plan_card().revise_button.click()
        app.processEvents()

        assert pm.snapshot(cfg, sid).state == pm.STATE_PLANNING
        # 计划正文回到了输入框（用户改完再发一句即可）
        composer = panel.input_text()
        for step in STEPS:
            assert step in composer, f"改一改之后输入框里缺了「{step}」"
        # 回到规划态 = 重新上锁，且这份稿子不能被执行
        assert _write(cfg, sid).ok is False
        assert pm.snapshot(cfg, sid).can_execute_plan is False
        assert not (workspace / "notes.txt").exists()
        assert pm.STATE_LABELS[pm.STATE_PLANNING] in panel.plan_badge_text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_void_makes_the_plan_impossible_to_execute(tmp_path):
    panel, _service, cfg = _panel(tmp_path)
    try:
        sid = _awaiting(panel, cfg)
        panel.plan_card().void_button.click()
        app.processEvents()

        snapshot = pm.snapshot(cfg, sid)
        assert snapshot.state == pm.STATE_OFF
        assert snapshot.status == pm.STATUS_VOIDED
        assert snapshot.can_execute_plan is False
        assert panel.plan_card() is None, "放弃之后卡要收起来（没有可点的动作了）"
        assert panel.plan_badge().isHidden()
        with pytest.raises(pm.IllegalTransition):
            pm.approve(cfg, sid)
        assert "放弃" in panel.state_text(), panel.state_text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 4. 只读期的反馈
def test_a_denied_write_says_why_in_the_conversation(tmp_path):
    """拒绝原因是**一句话**，不是 `plan_mode_readonly` 这样的英文码，也不是沉默。"""
    panel, service, cfg = _panel(tmp_path)
    workspace = _tools_ready(tmp_path, cfg)
    try:
        rid = _send(panel, service, "把 notes.txt 写一下")
        sid = panel.current_session_id()
        pm.enter(cfg, sid)

        # 真实链路的前半段：注册表 → 进度事件 → 旁白
        events = list(_registry(cfg, sid).run_stream(
            "fs_write", {"path": "notes.txt", "content": "x"}))
        outcome = events[-1]
        assert isinstance(outcome, at.ToolOutcome)
        assert outcome.ok is False and outcome.code == pm.CODE_READONLY
        assert not (workspace / "notes.txt").exists()
        progress = [event for event in events if isinstance(event, ap.ToolProgress)]
        assert progress, "被拒的调用必须有一条进度事件"
        lines = ap.ProgressNarrator().narrate(progress[-1])
        assert lines, "旁白不许把拒绝吞掉"

        # 真实链路的后半段：进度事件翻成一行 → 面板 → 步骤行（对话流）
        for line in lines:
            service.activity.emit(rid, "status", line)
        app.processEvents()

        visible = panel._bubbles[-1].steps_text()
        assert pm.CODE_READONLY not in visible, f"原因码原样上屏了：{visible}"
        assert "计划模式" in visible, f"对话流里没有一句人话原因：{visible}"
        assert "没成功" in visible or "被拦下" in visible
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_rewritten_denial_line_is_still_read_back_as_a_step(tmp_path):
    """改写过的拒绝行必须仍是"步骤行"（重开时回步骤条，不落进思考面板）。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "写个文件")
        pm.enter(cfg, panel.current_session_id())
        line = ap.ProgressNarrator().narrate(
            ap.result_progress("fs_write", {"path": "a.txt"}, ok=False,
                               code=pm.CODE_READONLY))[0]
        service.activity.emit(rid, "status", line)
        app.processEvents()
        stored = panel._bubbles[-1].steps_text()
        assert stored and pm.CODE_READONLY not in stored
        steps, others = activity_lines.split([stored])
        assert steps == [stored], f"重开时这一行没被认成步骤行：{steps!r} / {others!r}"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 5. 重开仍在
def test_the_awaiting_plan_card_reappears_after_a_reopen(tmp_path):
    panel, service, cfg = _panel(tmp_path)
    try:
        rid = _send(panel, service, "先给个方案，别动手")
        service.delta.emit(rid, "我先看看。")
        service.finished.emit(rid, "我看完了，方案如下。")
        app.processEvents()
        asst_session.store(cfg).flush()
        sid = _awaiting(panel, cfg)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()

    reopened = _reopen(cfg)
    try:
        assert reopened.current_session_id() == sid
        card = reopened.plan_card()
        assert card is not None and not card.isHidden(), "重开之后计划卡要按磁盘事实回来"
        for step in STEPS:
            assert step in card.text()
        assert pm.STATE_LABELS[pm.STATE_AWAITING_APPROVAL] in reopened.plan_badge_text()
    finally:
        reopened.close()
        reopened.deleteLater()
        _pump_deferred()
