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
