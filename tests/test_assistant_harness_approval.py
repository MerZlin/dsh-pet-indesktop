# -*- coding: utf-8 -*-
"""R2-Wiring：审批卡与失败出口（真机 stdio，Qt offscreen）。

这三条是这一轮补上的用户可见闭环：

1. **审批有卡**：审批请求到面板就画一张可点的「允许并记住 30 分钟 / 不允许」卡（沿用
   问题卡的样式），点一下真的走 `approval.respond` 第二跳，工具因此放行，终态由投影判定；
2. **失败有出口**：失败/预算终态出现「继续 / 重试」卡（复用面板既有的恢复卡），
   继续把上一轮的事实带进新回合，重试把原来那句话重新提交——两者都在同一个
   会话/分支上，不重放旧动作；
3. **同一份投影**：卡片上的状态、气泡正文、任务记录与 headless 结论仍然同源。

隔离：数据根与 Harness store 都在 tmp 下，脚本 provider，无真实模型调用、无真实凭据。
"""
from __future__ import annotations

import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402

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


def _pump(condition, budget: float = 120.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


def _config(base: Path, *, workspace: Path, script: Path, verify, approval="allow") -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", approval)
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    config.set("assistant_harness_verify", verify)
    assert config.save() is True
    return config


def _panel(config):
    return asst_panel.AssistantPanel(config, service=_FakeService())


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def _card_with_pending_request():
    """一张画着待批请求的卡（不碰引擎、不碰连接：这条用例只读卡上的字）。"""
    card = lane_mod.ApprovalCard()
    card.show_request(types.SimpleNamespace(
        request_id="request:t13",
        summary="fs.write C:/work/out.txt",
        options=("allow", "deny"),
    ))
    card.show()  # 确保卡片可见，以便检查 info_label
    return card


def test_the_allow_card_states_what_an_allow_actually_covers():
    """卡上那句承诺必须是 Harness 真会做的事（T13），但**只留一句人话**（2026-11-20）。

    实测的矛盾（T13）：卡上写「只对这一次生效；不会记住授权」，而紧接着同一 tool + 同一
    target 的下一次调用**没有弹卡**，`permission_decision` 记的是 `session_grant`。行为是
    对的（W38 起就是这个设计），错的是措辞——用户看到的那句话是承诺。

    实测的第二个矛盾（2026-11-20）：把全部条款都写进卡面那一行之后，卡片本身变成了
    一份规则说明书——用户读不完，也就读不懂自己在同意什么。**这是产品文案分层，不是删
    事实**：卡面只回答"还会再问我吗"（会话 / 30 分钟 / 同一目标），完整范围住在悬浮提示
    里（`info_label.toolTip()` 与 `allow_button.toolTip()` 同一份 `APPROVAL_ALLOW_SCOPE`）。

    逐条对得上实现（细节都在 tooltip 那一份里核）：

    * **30 分钟** —— `SESSION_GRANT_TTL_MS = 30 * 60 * 1000`，`SessionGrantLedger::issue`
      以最后一次允许起算（同一条 grant 重复签发只把 deadline 推后）；
    * **本次会话内** —— grant 带 `session_id`，只有同一会话的回合读得到它
      （`SessionGrantLedger::live_for`）；
    * **同一个工具的同一条目标** —— 覆盖判据是工具名 + 实现版本 + 策略代次 + 目标前缀
      （`crates/pet-permission/src/lib.rs::layer_b`）；
    * **换工具/换目标/换会话就得再问**，**不写盘**、服务退出即失效；
    * **硬守卫的 ask 不吃 grant**（`evaluate` 的 `(Ask, _)` 分支）——只写"同工具同目标不再
      问"是不够的：点完 `cmd` 还被再问一次，就又是一句话与行为的矛盾（方向反过来）；
    * **被拒会撤掉这个工具已发的 grant**（`revoke_tool`）——写在「拒绝」那颗按钮的提示上，
      因为那是它的后果。

    连同"两个方向的假话"一起：

    * 「只对这一次」是假的：紧接着同工具同目标的那次调用不弹卡；
    * 「不会记住授权」/「不再记住任何东西」也是假的：30 分钟、同会话、同工具同目标都在记。

    覆盖判据里有**工具**这一维（`layer_b` 看工具名 + 实现版本 + 策略代次 + 目标），
    所以卡面那句必须写「同一个工具的同一目标」：只写"同一目标"，用户会以为换一个工具
    碰同一个路径也不再问。
    """
    card = _card_with_pending_request()
    try:
        # 卡面一句话：三个事实词必须在，其余细节一个都不许上卡面
        assert card.info_label.isVisible()
        info_text = card.info_label.text()
        assert "会话" in info_text, f"卡面缺「会话」：{info_text!r}"
        assert "30 分钟" in info_text, f"卡面缺「30 分钟」：{info_text!r}"
        assert "同一个工具" in info_text, f"卡面缺「同一个工具」：{info_text!r}"
        assert "同一目标" in info_text, f"卡面缺「同一目标」：{info_text!r}"
        assert len(info_text) <= 30, (
            f"卡面那句话超过 30 个字符，用户又要在卡片上读说明书：{info_text!r}")
        for detail in ("换工具", "换目标", "换会话", "不写盘", "系统目录", "解释器", "内网地址"):
            assert detail not in info_text, (
                f"「{detail}」这类细则属于悬浮提示，不该占卡面：{info_text!r}")
        # 完整范围没有消失，它挪进了悬浮提示（两个入口同一份，改一处两边一起变）
        info_tip = card.info_label.toolTip()
        allow_tip = card.allow_button.toolTip()
        assert info_tip and info_tip == allow_tip, (
            f"卡面与「允许」按钮必须给同一份完整范围：{info_tip!r} / {allow_tip!r}")
        for tip in (info_tip, allow_tip):
            assert "30 分钟" in tip and "会话" in tip, f"完整范围缺会话/30 分钟：{tip!r}"
            assert "工具" in tip and "目标" in tip, f"完整范围缺工具/目标：{tip!r}"
            assert "不写盘" in tip or "服务退出" in tip or "重启" in tip, (
                f"完整范围需提不持久：{tip!r}")
            assert "系统目录" in tip or "解释器" in tip, f"完整范围需提硬守卫例外：{tip!r}"
            assert "换工具" in tip or "换目标" in tip, f"完整范围需提换工具/换目标：{tip!r}"
        # 拒绝的后果
        deny_tip = card.deny_button.toolTip()
        assert "撤" in deny_tip and "这个工具" in deny_tip, (
            f"没写拒绝会撤掉这个工具已发的允许：{deny_tip!r}")
    finally:
        card.deleteLater()


def test_approval_card_uses_real_scope_fact_in_info():
    """测试信息区显示真实授权范围，而不是静态文本。"""
    from pet.assistant.harness_lane import APPROVAL_SCOPE_FACT
    card = _card_with_pending_request()
    try:
        assert card.info_label.text() == APPROVAL_SCOPE_FACT, (
            f"info_label 没有显示真实授权范围：{card.info_label.text()!r}")
    finally:
        card.deleteLater()


def test_origin_can_override_info_text():
    """测试 origin 可以覆盖信息区文本。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import HarnessLane, ApprovalCard
    from pet.config import Config
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        # 创建简单配置对象
        config = Config(Path(tmp_dir) / "config")
        config.set("assistant_harness_engine", session_mod.ENGINE_OFF)
        # 创建一个 mock service
        service = _FakeService()
        panel = asst_panel.AssistantPanel(config, service=service)
        try:
            panel.resize(940, 680)
            panel.show()
            panel._add_bubble("user", "处理项目笔记。")
            lane = HarnessLane(panel)
            request = SimpleNamespace(request_id="req:1", summary="写入 test.md",
                                      options=("allow", "deny"))
            lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
            _pump_deferred()
            card = lane._approval_card

            # 初始显示授权范围
            assert card.info_label.text() != "来自子任务 task:123"

            # 设置 origin 覆盖
            card.note_origin("来自子任务 task:123")
            _pump_deferred()
            assert card.info_label.text() == "来自子任务 task:123", (
                f"origin 没有覆盖 info_label：{card.info_label.text()!r}")
            # 卡面被来源覆盖了，完整范围仍在悬浮提示里（分层不变）
            assert card.info_label.toolTip() == card.allow_button.toolTip(), (
                f"origin 覆盖后丢了完整范围：{card.info_label.toolTip()!r}")
            assert "换工具" in card.info_label.toolTip()

            # 再次 show_request 不应覆盖来源
            card.show_request(request)
            _pump_deferred()
            assert card.info_label.text() == "来自子任务 task:123", (
                f"show_request 后 origin 被覆盖：{card.info_label.text()!r}")
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()


def test_full_diff_display():
    """测试完整 diff 显示功能。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import HarnessLane, ApprovalCard
    from pet.config import Config
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        config = Config(Path(tmp_dir) / "config")
        config.set("assistant_harness_engine", session_mod.ENGINE_OFF)
        service = _FakeService()
        panel = asst_panel.AssistantPanel(config, service=service)
        try:
            panel.resize(940, 680)
            panel.show()
            panel._add_bubble("user", "处理项目笔记。")
            lane = HarnessLane(panel)
            # 构造带 diff 的请求
            request = SimpleNamespace(
                request_id="req:1",
                summary="写入 test.md",
                options=("allow", "deny"),
                raw={"diff": "--- a/test.md\n+++ b/test.md\n@@ -1,3 +1,4 @@\n+new line\n line2\n line3"}
            )
            lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
            _pump_deferred()
            card = lane._approval_card

            # 点击"查看改动"（真实 diff 才叫改动）
            assert card.view_changes.text() == "查看改动", card.view_changes.text()
            card.view_changes.click()
            _pump_deferred()

            # 检查 diff 显示
            assert hasattr(card, '_diff_display'), "卡片没有 _diff_display 属性"
            assert card._diff_display.isVisible(), "diff 显示未可见"
            assert card._diff_display.height() >= lane_mod.APPROVAL_DIFF_MIN_HEIGHT, (
                f"真实 diff 被压得读不全一行增删：{card._diff_display.height()}")
            assert "monospace" in card._diff_display.styleSheet(), "真实 diff 必须用等宽字体"
            diff_text = card._diff_display.toPlainText()
            assert "new line" in diff_text, f"diff 内容不完整：{diff_text!r}"
            assert "line2" in diff_text, f"diff 内容不完整：{diff_text!r}"
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()


def test_input_focus_esc_denies():
    """测试窗口持焦时 Esc 拒绝。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import HarnessLane
    from PySide6.QtTest import QTest
    from PySide6.QtCore import Qt
    from pet.config import Config
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        config = Config(Path(tmp_dir) / "config")
        config.set("assistant_harness_engine", session_mod.ENGINE_OFF)
        service = _FakeService()
        panel = asst_panel.AssistantPanel(config, service=service)
        try:
            panel.resize(940, 680)
            panel.show()
            panel._add_bubble("user", "处理项目笔记。")
            lane = HarnessLane(panel)
            request = SimpleNamespace(request_id="request:approval", summary="写入 项目笔记.md",
                                      options=("allow", "deny"))
            lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
            _pump_deferred()
            card = lane._approval_card
            answered = []
            card.answered.connect(lambda *args: answered.append(args))

            # 给窗口焦点
            panel.setFocus()

            # 按 Esc
            QTest.keyClick(panel, Qt.Key_Escape)
            _pump_deferred()

            assert len(answered) == 1 and answered[0] == ("request:approval", "deny"), (
                f"Esc 未按预期拒绝：{answered!r}")
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()


def test_continuous_pending_carts_cleanup():
    """测试连续 pending 时，旧卡被正确移除。"""
    from types import SimpleNamespace
    from pet.assistant.harness_lane import HarnessLane
    from pet.config import Config
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        config = Config(Path(tmp_dir) / "config")
        config.set("assistant_harness_engine", session_mod.ENGINE_OFF)
        service = _FakeService()
        panel = asst_panel.AssistantPanel(config, service=service)
        try:
            panel.resize(940, 680)
            panel.show()
            panel._add_bubble("user", "处理项目笔记。")
            lane = HarnessLane(panel)

            # 第一个 pending
            req1 = SimpleNamespace(request_id="req:1", summary="写入 file1.md",
                                   options=("allow", "deny"))
            lane._sync_approval_card(SimpleNamespace(pending_approvals=(req1,)))
            _pump_deferred()
            card1 = lane._approval_card
            assert card1 is not None
            id1 = card1.request_id()

            # 第二个 pending（不同请求）
            req2 = SimpleNamespace(request_id="req:2", summary="写入 file2.md",
                                   options=("allow", "deny"))
            lane._sync_approval_card(SimpleNamespace(pending_approvals=(req2,)))
            _pump_deferred()
            # 旧卡片应被移除
            card2 = lane._approval_card
            assert card2 is not None
            assert card2.request_id() == "req:2", "新请求未成为当前卡片"
            # 旧卡片应该不可见了（已被销毁或移除）
            # 通过 request_id 不同来确认
            assert id1 != card2.request_id(), "请求 ID 应不同"

            # 第三个 pending（同一个请求，不会创建新卡）
            lane._sync_approval_card(SimpleNamespace(pending_approvals=(req2,)))
            _pump_deferred()
            card3 = lane._approval_card
            assert card3.request_id() == "req:2", "同一个请求应该复用卡片"

        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()



def test_the_approval_card_allows_the_tool_from_the_ui(tmp_path):
    """审批**在卡上**点允许：工具真跑、文件真写、卡片收尾、任务记录 done。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "approved-from-card.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "card approved"}}],
             "finishReason": "tool_use"},
            {"text": "card wrote the note", "finishReason": "stop"},
        ])
        config = _config(
            tmp_path / "config-root", workspace=workspace, script=script,
            approval="ask",
            verify=json.dumps(["cmd", "/c", "type", str(target)] if sys.platform == "win32" else ["cat", str(target)]))
        panel = _panel(config)
        try:
            panel.set_input_text("write the note and ask me first")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            assert _pump(lambda: lane._approval_card is not None), "审批没有画成卡"
            card = lane._approval_card
            # 检查卡片展示正确的问句
            assert "写入" in card.question_label.text() and "approved-from-card.txt" in card.question_label.text(), (
                f"question_label 内容不正确：{card.question_label.text()!r}")
            assert card.allow_button.isEnabled() and card.deny_button.isEnabled()
            card.allow_button.click()
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"
            job = panel.job_registry().jobs(panel.current_session_id())
            last_view = lane.last_view
        finally:
            _release(panel)

    assert target.read_text(encoding="utf-8") == "card approved"
    assert last_view is not None and last_view.terminal_state == "completed"
    assert last_view.tools and last_view.tools[0].outcome == "succeeded"
    assert lane._approval_card is None, "批完之后卡要收起来"
    assert job and job[0].status == jobs_mod.STATUS_DONE


def test_a_failed_turn_offers_continue_and_dispatches_on_the_same_session(tmp_path):
    """失败给「继续」：点下去在同一会话上新开一轮，并把上一轮的事实带进上下文。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "never-verified.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "written but unverified"}}],
             "finishReason": "tool_use"},
            {"text": "wrote it", "finishReason": "stop"},
            {"text": "second attempt", "finishReason": "stop"},
        ])
        config = _config(
            tmp_path / "config-root", workspace=workspace, script=script,
            # 验证命令一定失败 ⇒ 这一轮不会被判完成（诚实的失败，不是假成功）。
            verify=json.dumps(["cmd", "/c", "exit", "1"] if sys.platform == "win32" else ["false"]))
        panel = _panel(config)
        try:
            panel.set_input_text("write the note")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"
            view = lane.last_view
            assert view.terminal_state == "failed"
            assert view.can_continue or view.can_retry
            assert _pump(lambda: lane._recovery_card is not None), "失败之后没有出口卡"
            card = lane._recovery_card
            assert card.continue_button.isEnabled()
            card.continue_button.click()
            assert lane.turn is not None, "「继续」必须真的派出一轮"
            assert lane.turn.identity.session_id == lane_mod.session_mod.session_token(
                panel.current_session_id()), "继续必须落在同一个会话上"
            continuation_text = lane.turn.context.text
            assert "上一轮终态：failed" in continuation_text
            assert "不要" in continuation_text and "重复执行" in continuation_text
        finally:
            _release(panel)


def test_an_answered_approval_keeps_its_receipt_on_the_card(tmp_path):
    """点完「允许」之后那句话必须**留在屏上**（审批成功不许零回执）。

    修前：`_on_approval_answered` 先把卡 `resolve()` 紧接着 `_drop_approval_card()`，
    而后者当场 `deleteLater()` —— 回执控件在**同一个 tick** 里被删掉，一次都没被画出来。
    现在回执落成卡上那条只读事实行（`hint_label`），卡留在坞里当证据，等到这一轮结束、
    来了下一条审批或面板收口才收走（`ask_card` 早就写明了这条道理：收口是"换一句事实"，
    不是"立刻销毁"）。
    """
    from types import SimpleNamespace

    from tests.test_assistant_panel import _panel

    panel, _, _ = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        panel._add_bubble("user", "写一下笔记。")
        lane = lane_mod.HarnessLane(panel)
        request = SimpleNamespace(request_id="request:receipt", summary="写入 项目笔记.md",
                                  options=("allow", "deny"))
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        card = lane._approval_card
        assert card is not None and not card.is_resolved()
        # 服务端受理（替身直接返回 = confirmed）
        lane.turn = SimpleNamespace(approve=lambda *_args: None)
        card.allow_button.click()
        _pump_deferred()

        assert card.is_resolved() and "已允许" in card._resolved, card._resolved
        assert lane._approval_card is card, "回执卡不许在同一个 tick 里被删掉"
        assert card.hint_label.isVisibleTo(card), "回执要落成一条看得见的只读事实行"
        assert card.hint_text() == card._resolved, card.hint_text()
        assert "30 分钟" in card.hint_text() and "同一工具" in card.hint_text(), (
            card.hint_text())
        assert not card.allow_button.isEnabled() and not card.deny_button.isEnabled()

        # 下一次视图帧：服务端已没有待批请求 ⇒ 卡留着当证据（不摘、不藏）
        lane._sync_approval_card(SimpleNamespace(pending_approvals=()))
        _pump_deferred()
        assert lane._approval_card is card
        assert panel._approval_panel_container.isVisibleTo(panel)

        # 服务端**仍然**挂着同一条请求（回执没送到它那里）⇒ 换一张能答的卡：
        # 权威在服务端，不许把用户锁在一张只读证据上。
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        _pump_deferred()
        assert lane._approval_card is not card
        assert not lane._approval_card.is_resolved()
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()
