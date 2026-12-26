# -*- coding: utf-8 -*-
"""真机端到端：**显式声明 artifacts 判据**在真 `pet-harness` 二进制 + 真面板上跑完一轮。

W30-N07 裁决（2026-11-17）§4 之后，产品侧不再有"缺省就补产物档"那条默认——缺省 /
空白 / off 一律不声明 VerifySpec（Harness 收口成第五态 `delivered_unverified`）。
**显式**那一档在本批（W58，2026-11-17）有了配置落点：`assistant_harness_verify` 写
`artifacts`（或 `{"mode": "artifacts"}`）就是"按产物校验"，序列化只有
`harness_session.verification_spec` 一处。所以下面两条用例走的是**真配置 → 真提交 →
真 Harness 判定**这条完整链，不再替换任何一道缝。这一组用例守的仍然是**产物验证路径
本身**，不是"默认是什么"：

1. 显式 `verifySpec {mode: "artifacts"}` 被 Harness 接受，一轮**真写了文件**的回合被判成
   `completed`，状态行写的是「产物已核对（未做功能检查）」——不是"测试通过"（那一档没跑
   任何功能检查）；
2. 同一档在"这一轮什么都没写"时**不会**判完成：失败就是失败，不给假成功。

**为什么按能力跳过**：产物档要带 `verify-artifacts` 子命令的新构建才认。这台机器上装
的二进制如果比源码旧，这一组用例会**跳过**（跳过的理由写清"需要新构建"），而不是把
"这台机器没装新二进制"报成"产品路径坏了"，也不是把跳过说成通过。
`PET_HARNESS_BIN` 指到一份带该能力的构建上，这组用例就会真的跑一遍。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QToolButton  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_agent_docx import _PARAGRAPH_ONE, build_docx  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()


def _supports_artifacts(binary) -> bool:
    """这份二进制认不认 `verifySpec {mode: "artifacts"}`（判据是它自报的子命令）。"""
    if binary is None:
        return False
    try:
        made = subprocess.run(
            [str(binary), "--help"], capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except (OSError, subprocess.SubprocessError):
        return False
    return "verify-artifacts" in f"{made.stdout}\n{made.stderr}"


pytestmark = pytest.mark.skipif(
    not _supports_artifacts(HARNESS_BINARY),
    reason=("这台机器上的 pet-harness 还不认 verifySpec {mode: artifacts}"
            "（需要带 verify-artifacts 子命令的新构建）；用 PET_HARNESS_BIN 指过去即可真跑"),
)


def _pump(condition, budget: float = 180.0) -> bool:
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
    # W58：产物档的**配置落点**（同一项、同一套序列化）。写这一格就是"按产物校验"，
    # 没有任何替身：下面两条用例读的就是产品读的那一份配置。
    config.set("assistant_harness_verify", session_mod.VERIFY_MODE_ARTIFACTS)
    assert config.save() is True
    return config


def _lane_with_model_limits(panel, config):
    """面板那条 lane，但接线显式声明模型的窗口/输出上限。

    新构建要求"模型上限是事实、不许猜"，脚本 provider 也一样；测试用的脚本没有模型
    元数据，所以这里像真实 provider 设置那样把两个数交过去（产品代码不改）。
    """
    lane = lane_mod.lane_for(panel)
    assert lane is not None
    lane._assistant = session_mod.HarnessAssistant(
        config,
        args=("--context-window", "131072", "--max-output-tokens", "8192"))
    return lane


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def test_the_declared_artifacts_tier_completes_and_says_what_was_checked(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "note.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "产物在这里"}}],
             "finishReason": "tool_use"},
            {"text": "写好了", "finishReason": "stop"},
        ])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            lane = _lane_with_model_limits(panel, config)
            source = build_docx(tmp_path / "季度报告.docx", [_PARAGRAPH_ONE])
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            assert panel.attachments.add_attachments([source]) == [source]

            panel.set_input_text("写一份说明")
            panel.send_message()
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"

            assert lane._verify_mode == "artifacts"
            view = lane.last_view
            assert view is not None and view.terminal_state == "completed", (
                view.terminal_state if view else None, panel.state_text())
            state = panel.state_text()
            assert "产物已核对（未做功能检查）" in state, state
            assert "测试通过" not in state
            job = panel.job_registry().jobs(panel.current_session_id())
            assert job and job[0].status == jobs_mod.STATUS_DONE
            # 附件真的进了工作区，字节与源文件一致（模型按路径就能打开它）
            staged = [path for path in (workspace / ".dsh-attachments").glob("*/*")]
            assert len(staged) == 1, staged
            assert hashlib.sha256(staged[0].read_bytes()).hexdigest() == digest
            assert target.read_text(encoding="utf-8") == "产物在这里"
        finally:
            _release(panel)


def test_the_real_turn_leaves_a_clickable_artifact_that_opens_that_file(tmp_path,
                                                                     monkeypatch):
    """T13 实机缺口的端到端验收：真回合写了文件 ⇒ 那一行有可点开的产物入口。

    这是 W56 报告里那条事实的**反例**：真面板 + 真 `pet-harness` + 真 `fs.write`，
    跑完之后那一行工具步骤上必须有一个产物入口，点开时交出来的路径就是刚写下的那个
    文件。OS 出口换成记录器（不去弹资源管理器），其余一律是生产链路。
    """
    from pet.assistant import artifacts as artifacts_mod

    opened: list[str] = []
    monkeypatch.setattr(artifacts_mod, "open_artifact",
                        lambda path: (opened.append(str(path)) or ""))
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "stub-note.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "stub"}}],
             "finishReason": "tool_use"},
            {"text": "好了", "finishReason": "stop"},
        ])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            _lane_with_model_limits(panel, config)
            panel.set_input_text("写个 stub")
            panel.send_message()
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"

            bubble = panel._bubbles[-1]
            written = [getattr(fact, "path", "") or str(fact.get("path") or "")
                       for card in bubble.steps.tool_cards()
                       for fact in card.get("artifacts") or ()]
            assert any(path.replace("\\", "/").endswith("stub-note.txt")
                       for path in written), written
            buttons = bubble.steps.findChildren(QToolButton, "assistant-step-artifact")
            assert len(buttons) == 1, "真回合写了文件，那一行必须有一个可点开的产物入口"
            buttons[0].click()
            assert [path.replace("\\", "/") for path in opened] == [
                path.replace("\\", "/") for path in written], (opened, written)
        finally:
            _release(panel)


def test_the_declared_artifacts_tier_does_not_claim_completion_without_artifacts(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, [{"text": "我只是说了句话", "finishReason": "stop"}])
        config = _config(tmp_path / "config-root", workspace=workspace, script=script)
        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            lane = _lane_with_model_limits(panel, config)
            panel.set_input_text("只说话，不写文件")
            panel.send_message()
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"

            view = lane.last_view
            assert view is not None and view.terminal_state == "failed", (
                "这一轮什么都没写：产物档没有可核对的东西，不许判完成",
                view.terminal_state if view else None)
            state = panel.state_text()
            assert "产物已核对" not in state, state
            job = panel.job_registry().jobs(panel.current_session_id())
            assert job and job[0].status == jobs_mod.STATUS_FAILED
        finally:
            _release(panel)
