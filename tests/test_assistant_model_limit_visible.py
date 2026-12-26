# -*- coding: utf-8 -*-
"""F8 的「明示」必须落到用户眼前：`model_limits` 那几句裁剪/补全的话要有人渲染。

修前的事实：`harness_session._model_limits` 已经把「「最大输出 Token」由 100000 调为
8192…」写进 `HarnessAssistant.model_limits["notes"]`，`effectiveOutput` 也在那一格里，
但**卡片、气泡、状态行、诊断面一处都没读它**——用户在界面上看不到自己填的数字被改过。
`tests/test_harness_model_limits.py` 只验到"事实算对了"，这一份验"事实上了屏"。

AUTO-MODEL Task A 之后，产品**不再补**输出上限（缺的那一半由 Harness 按窗口派生），所以
这一份只钉两件事：

1. 用户**真的设过**的偏好被裁小 → 那句短话出现在**状态行**（可见、不用悬停），完整的
   `notes` 与 `effectiveOutput` 出现在同一格气泡的悬停（诊断面）；
2. 没有"用户数字被改动"这件事时（声明齐、没声明、或上限是派生出来的）→ 状态行不许为它
   占一个字；派生这件事本身只在诊断面说一次。

模型额度事实由产品自己算（`model_limit_facts`，措辞不在这里手写），只把结果交给
`HarnessAssistant.model_limits`——界面读的就是这一格（`harness_session` 原文：「界面与
诊断读这一格，不必回头去解析 argv」）。这一轮本身跑脚本 provider（没有真实模型调用），
所以"补/裁"这件事只能由那一格事实进入界面，不会被别处覆盖。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)
from tests.test_harness_model_limits import _Provider  # noqa: E402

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


def _config(base: Path, *, workspace: Path, script: Path) -> Config:
    config = Config(base=base)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", "allow")
    config.set("assistant_harness_root", str(base / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    assert config.save() is True
    return config


def _run_one_turn(tmp_path, provider) -> tuple[asst_panel.AssistantPanel, str, str]:
    """跑一条真回合，返回（面板, 状态行文字, 那一格气泡的悬停全文）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    script = write_script(tmp_path, [{"text": "收到", "finishReason": "stop"}])
    config = _config(tmp_path / "config-root", workspace=workspace, script=script)
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None
        assistant = lane.assistant()
        assert assistant is not None
        # 界面读的就是这一格：事实由产品自己算，这里只负责把它放到接线对象上。
        assistant.model_limits = session_mod.model_limit_facts(provider)
        panel.set_input_text("说一句话")
        panel.send_message()
        assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"
        bubble = panel._bubbles[-1]
        return panel, panel.state_text(), bubble.toolTip()
    finally:
        lane_mod.close_lane(panel)
        panel.deleteLater()
        _pump_deferred()


def test_a_clipped_explicit_preference_is_visible_on_the_state_row_and_in_the_diagnostics(
    tmp_path,
):
    """用户真的设过的偏好被裁小 → 界面必须当面说清（数字、方向、实际值）。"""
    provider = _Provider(
        context_window=100_000, max_output_tokens=None,
        max_tokens=200_000, max_tokens_explicit=True,
    )
    facts = session_mod.model_limit_facts(provider)
    assert facts["preferenceClippedFrom"] == 200_000, facts
    assert facts["effectiveMaxTokens"] == 100_000, "窗口就是这一轮的可用额度"
    assert facts["effectiveOutput"] is None, "输出上限由 Harness 派生，产品没选过值"

    with isolated(tmp_path):
        _panel, state, tip = _run_one_turn(tmp_path, provider)

    # 用户填的 200000 被改成了 100000 —— 这件事必须当面说（状态行，不用悬停）。
    # 2026-11-23 复审 P1：这两处都在屏上，所以数字走紧凑尺（`200k→100k`）；
    # 事实本身仍是精确整数（上面两行断言没动）。
    assert "输出上限 200k→100k" in state, state
    assert "由 200k 调为 100k" in tip, tip
    # 长整数不许在这两面出现（诊断面的 `notes` 原文同样算"屏上"）
    assert "200000" not in state and "100000" not in state, state
    assert "200000" not in tip and "100000" not in tip, tip
    # 诊断面只陈述产品真的交出去的那个偏好，不声称一个它没选的模型额度。
    assert "输出额度（--max-output-tokens）" not in tip, tip


def test_a_derived_ceiling_is_explained_once_and_never_on_the_state_row(tmp_path):
    """只声明窗口 → 上限由 Harness 派生：状态行不说话，诊断面说一次（派生的、不是事实）。"""
    provider = _Provider(context_window=131_072, max_output_tokens=None, max_tokens=None)
    facts = session_mod.model_limit_facts(provider)
    assert facts["outputDerived"] is True
    assert facts["effectiveOutput"] is None, "产品没有选过任何输出值"

    with isolated(tmp_path):
        _panel, state, tip = _run_one_turn(tmp_path, provider)

    assert "输出上限" not in state, state
    assert "派生" in tip, tip
    assert "输出额度（--max-output-tokens）" not in tip, tip


def test_nothing_is_said_when_no_limit_was_filled_or_clipped(tmp_path):
    """两个数字都声明齐、用户偏好也装得下 → 状态行不许为这件事多一个字。"""
    provider = _Provider(
        context_window=131_072, max_output_tokens=8192,
        max_tokens=4096, max_tokens_explicit=True,
    )
    facts = session_mod.model_limit_facts(provider)
    assert facts["notes"] == (), facts["notes"]

    with isolated(tmp_path):
        _panel, state, tip = _run_one_turn(tmp_path, provider)

    assert "输出上限" not in state, state
    assert "输出上限" not in tip, tip
    # 诊断面照旧回答"这一轮真的用了多少输出额度"，那不是"补/裁"的提示。
    assert "输出额度（--max-output-tokens）8.2k" in tip, tip


def test_a_provider_that_declares_nothing_keeps_both_surfaces_word_for_word(tmp_path):
    """一个都没声明（上限交给服务商自己报）→ 状态行与悬停都不许多出任何一句。

    这是**出厂形态**：绝大多数用户没填过这两个数，所以这一条不许靠"反正没人看"糊过去。
    """
    provider = _Provider(context_window=None, max_output_tokens=None, max_tokens=None)

    with isolated(tmp_path):
        _panel, state, tip = _run_one_turn(tmp_path, provider)

    assert "输出上限" not in state, state
    assert "输出额度" not in tip, tip
    assert "输出上限" not in tip, tip
