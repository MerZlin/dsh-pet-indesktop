# -*- coding: utf-8 -*-
"""R2-Wiring：Harness 真正接进 4.5 肥鱼助手与 headless（真机 stdio，无 mock）。

这一批的验收口径不是"函数被调用过"，而是：

1. **一次提交真的走完**：`session.submit` → 受控工具 → Harness 侧独立验证 → 终态，
   文件真的写出来、验证命令真的跑过，没有独立验证就不许 `completed`；
2. **四处同源同码**：面板视图、气泡视图、job 记录、headless 结论全部来自同一份
   canonical 投影（`SessionProjection`），`projectionDigest` 逐字相同；本进程里
   找不到第二份折叠；
3. **取消 / 恢复 / 终态**：取消只发 `turn.cancel`（回执不是终态），终态由投影判定；
   关掉再重开（新实例、同一 store）能以游标 attach 并重建同一个终态；
4. **助手路径不写第二份真相**：跑完一轮之后配置目录里没有 `sessions/`、`journal/`、
   `jobs/`、审计文件——会话与执行权威都在 Harness 的 store 里；
5. **不回落**：引擎关着 / 二进制不在时是**可见失败**，绝不偷偷换成进程内 provider。

隔离：数据根在 tmp 下，`APPDATA`/`TEMP` 等重定向到 tmp，`PYTHONDONTWRITEBYTECODE=1`，
子进程不拿任何 API key（脚本 provider，没有真实模型）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pet.assistant import harness_projection as view_mod
from pet.assistant import harness_lane as lane_mod
from pet.assistant import panel as asst_panel
from pet.assistant import harness_session as session_mod
from pet.assistant import jobs as jobs_mod
from pet.config import Config
from pet.harness_client import SessionIdentity

from tests.test_assistant_panel import _FakeService, _pump_deferred
from tests.test_harness_client_support import (
    categories,
    harness_binary,
    isolated,
    make_identity,
    payloads,
    verification_exit_zero,
    verification_file,
    wait_until,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)
app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 夹具
def _assistant(tmp_path, *, workspace=None, root=None, script=None, approval="allow",
               engine=session_mod.ENGINE_STDIO):
    return session_mod.HarnessAssistant(
        None,
        engine=engine,
        root=root if root is not None else tmp_path / "store",
        workspace=workspace if workspace is not None else tmp_path / "workspace",
        script=script if script is not None else write_script(tmp_path, [], name="script-empty.json"),
        approval=approval,
        # `test.sleep` is the probe that holds a tool open so a cancel or a steer can land
        # mid-turn, and since B14/F15 it is not in the production tool set: a caller that
        # wants it says so. Every assistant this file builds is the same shape of turn.
        args=("--test-tools",),
    )


def _write_script(tmp_path, turns, name="script.json"):
    return write_script(tmp_path, turns, name=name)


def _tool_then_text(target, content):
    return [
        {"toolCalls": [{"name": "fs.write",
                        "arguments": {"path": str(target).replace("\\", "/"),
                                      "content": content}}],
         "finishReason": "tool_use"},
        {"text": "wrote the note", "finishReason": "stop"},
    ]


# ------------------------------------------------- 1. 提交 → 工具 → 验证 → 终态
def test_a_submitted_turn_runs_a_tool_and_completes_only_with_verification(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "note.txt"
        content = "verified by the harness"
        script = _write_script(tmp_path, _tool_then_text(target, content))
        assistant = _assistant(tmp_path, workspace=workspace, script=script)
        try:
            turn = assistant.submit_turn(
                "write the note",
                session_id="wiring-1",
                turn_id="turn-wiring-1",
                nonce="wiring-1",
                verification=verification_file(target, content, cwd=workspace),
            )
            receipt = turn.submit()
            assert receipt.duplicate_of is None
            assert receipt.receipt.get("receiptId")
            view = turn.wait(timeout=90)
        finally:
            assistant.close()

    # 终态来自 Harness 的独立验证，不是"我说我完成了"。
    assert view.terminal_state == view_mod.TERMINAL_COMPLETED
    assert view.tools and view.tools[0].tool_name == "fs.write"
    assert view.tools[0].outcome == "succeeded"
    assert target.read_text(encoding="utf-8") == content
    assert view.body == "wrote the note"
    assert view.finalization_attempts is not None
    assert view.issues == (), f"干净的一轮不该有投影问题：{view.issues}"


def test_panel_bubble_and_job_read_one_projection_and_one_digest(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "digest.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "same source"))
        assistant = _assistant(tmp_path, workspace=workspace, script=script)
        try:
            turn = assistant.submit_turn(
                "write the digest note",
                session_id="wiring-2",
                turn_id="turn-wiring-2",
                nonce="wiring-2",
                verification=verification_exit_zero(workspace),
            )
            turn.submit()
            view = turn.wait(timeout=90)
            # 同一份 canonical 再过一遍表现层：结论必须逐字相同（谁算都一样）。
            again = view_mod.HarnessProjection(
                turn.client.projection(turn.identity)).snapshot()
        finally:
            assistant.close()

    job = view.job_view()
    assert job["summary"] == view.summary
    assert job["reason_codes"] == list(view.reason_codes)
    assert job["projection_digest"] == view.projection_digest
    assert view.projection_digest == again.projection_digest
    assert job["status"] == jobs_mod.STATUS_DONE
    assert job["note"] == "" and job["progress_state"] == view_mod.PROGRESS_ENDED
    # job 记录的摘要指纹就是契约那条 g1-cjson-v1（L4/L5）。
    assert view.projection_digest == view_mod._cjson_digest({
        "turnId": view.turn_id,
        "terminalState": view.terminal_state,
        "reasonCodes": list(view.harness_reason_codes),
    })


def test_headless_headless_uses_the_same_projection_for_its_verdict(tmp_path):
    with isolated(tmp_path):
        from pet import agent_headless

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "headless.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "headless truth"))
        config = Config(base=tmp_path / "config-root")
        lines: list[dict] = []
        result = agent_headless.run_agent(
            "write the headless note",
            workspace=workspace,
            config=config,
            turn_id="turn-headless-wiring",
            session_id="headless-wiring",
            emit=lines.append,
            harness=True,
            harness_script=str(script),
            harness_approval="allow",
            verify=json.dumps((["cmd", "/c", "type", str(target)] if sys.platform == "win32"
                                else ["cat", str(target)])),
            timeout=90,
        )

    assert result.exit_code == agent_headless.EXIT_OK
    assert result.status == "completed"
    assert result.text == "wrote the note"
    assert result.trace["source"] == "harness"
    assert result.trace["terminalState"] == view_mod.TERMINAL_COMPLETED
    assert result.trace["projectionDigest"].startswith("sha256:")
    assert result.trace["calls"] and result.trace["calls"][0]["outcome"] == "succeeded"
    finished = [line for line in lines if line.get("type") == "turn_finished"]
    assert finished and finished[-1]["exit_code"] == agent_headless.EXIT_OK
    assert finished[-1]["projection_digest"] == result.trace["projectionDigest"]
    # 终态那一行里 job 的 activity 行已经清空（L6），不是面板那边事后补的。
    assert finished[-1]["job_note"] == ""
    # headless 也没有写第二份会话/journal（同一轮只在 Harness 的 store 里）。
    for name in ("sessions", "journal", "jobs"):
        assert not (config.dir / name).exists(), f"headless 不该写 {name}"


# ---------------------------------------------------------------- 2. 取消
def test_cancel_ends_the_turn_and_the_terminal_record_has_no_note(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 4000}}],
             "finishReason": "tool_use"},
            {"text": "MUST-NOT-APPEAR", "finishReason": "stop"},
        ])
        assistant = _assistant(tmp_path, workspace=workspace, script=script)
        try:
            turn = assistant.submit_turn(
                "sleep a while", session_id="wiring-cancel", turn_id="turn-cancel",
                nonce="cancel-1")
            turn.submit()
            projection = turn.client.projection(turn.identity)
            wait_until(lambda: "tool_call" in categories(projection), timeout=30)
            assert turn.view().can_cancel is True
            ack = turn.cancel()
            assert ack.cancel_requested is True
            assert ack.quiescent is False, "取消回执不许声称执行已经静止"
            view = turn.wait(timeout=60)
            envelopes = json.dumps([event.envelope for event in projection.events])
        finally:
            assistant.close()

    assert view.terminal_state == view_mod.TERMINAL_CANCELLED
    assert "MUST-NOT-APPEAR" not in envelopes
    job = view.job_view()
    assert job["status"] == jobs_mod.STATUS_CANCELLED
    assert job["note"] == "" and job["progress_state"] == view_mod.PROGRESS_ENDED
    assert job["cancel_reason"] == "user_stop"
    assert view.can_cancel is False
    assert view.summary, "终态必须有话说（已停下）"


# ---------------------------------------------------------------- 3. 恢复
def test_resume_rebuilds_the_same_terminal_view_from_the_durable_history(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "resume.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "resume truth"))
        store = tmp_path / "store"
        first = _assistant(tmp_path, workspace=workspace, script=script, root=store)
        try:
            turn = first.submit_turn(
                "write then resume",
                session_id="wiring-resume",
                turn_id="turn-resume",
                nonce="resume-1",
                verification=verification_file(target, "resume truth", cwd=workspace),
            )
            turn.submit()
            before = turn.wait(timeout=90)
        finally:
            first.close()

        # 关掉再重开：新实例、同一个 store、同一条会话——只补不重放。
        second = _assistant(tmp_path, workspace=workspace, script=None, root=store)
        try:
            resumed = second.attach_turn("wiring-resume", turn_id="turn-resume")
            after = resumed.wait(timeout=30)
            identity = resumed.identity
            projection = resumed.client.projection(identity)
            assert projection.pending_gap is None
            sequences = [event.sequence for event in projection.events]
        finally:
            second.close()

    assert after.terminal_state == before.terminal_state == view_mod.TERMINAL_COMPLETED
    assert after.body == before.body == "wrote the note"
    assert after.projection_digest == before.projection_digest
    assert sequences == sorted(set(sequences)), "重放必须连续且不重复"
    assert len(sequences) >= 4


# ---------------------------------------------------------------- 4. 审批
def test_approval_allow_releases_the_tool_and_deny_never_runs_it(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "approved.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "approved content"))
        assistant = _assistant(tmp_path, workspace=workspace, script=script,
                              approval="ask")
        seen: list = []
        try:
            turn = assistant.submit_turn(
                "write with approval",
                session_id="wiring-approve",
                turn_id="turn-approve",
                nonce="approve-1",
                verification=verification_file(target, "approved content", cwd=workspace),
                approval_decider=lambda request: (seen.append(request), "allow")[1],
            )
            turn.submit()
            view = turn.wait(timeout=90)
            decisions = [entry.get("decision")
                         for entry in payloads(turn.client.projection(turn.identity),
                                               "permission_decision")]
        finally:
            assistant.close()

        assert seen, "审批必须真的走到接线层，而不是被服务端默认放行"
        assert seen[0].options == ("allow", "deny")
        assert target.read_text(encoding="utf-8") == "approved content"
        assert view.terminal_state == view_mod.TERMINAL_COMPLETED
        assert decisions == ["allow"]

        def _decide(_request):
            return "deny"

        denied_root = tmp_path / "workspace-deny"
        denied_root.mkdir(parents=True, exist_ok=True)
        denied = denied_root / "denied.txt"
        deny_script = _write_script(tmp_path, _tool_then_text(denied, "nope"),
                                    name="script-deny.json")
        denier = _assistant(tmp_path, workspace=denied_root, script=deny_script,
                            approval="ask")
        try:
            deny_turn = denier.submit_turn(
                "write anyway",
                session_id="wiring-deny",
                turn_id="turn-deny",
                nonce="deny-1",
                verification=verification_exit_zero(denied_root),
                approval_decider=_decide,
            )
            deny_turn.submit()
            deny_view = deny_turn.wait(timeout=90)
            outcomes = [entry.get("outcome")
                        for entry in payloads(deny_turn.client.projection(deny_turn.identity),
                                              "tool_result")]
        finally:
            denier.close()

    assert not denied.exists(), "deny 之后工具不许执行"
    assert outcomes == ["not_started"]
    assert deny_view.tools and deny_view.tools[0].approval in ("", view_mod.APPROVAL_DENIED)


# ---------------------------------------------------------------- 5. 转向
def test_steering_is_a_submission_on_the_same_turn(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = _write_script(tmp_path, [
            {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 800}}],
             "finishReason": "tool_use"},
            {"text": "second round", "finishReason": "stop"},
        ])
        assistant = _assistant(tmp_path, workspace=workspace, script=script)
        try:
            turn = assistant.submit_turn(
                "start", session_id="wiring-steer", turn_id="turn-steer", nonce="steer-1")
            turn.submit()
            projection = turn.client.projection(turn.identity)
            wait_until(lambda: "tool_call" in categories(projection), timeout=30)
            steered = turn.steer("also do this", message_id="steering-1")
            turn.wait(timeout=60)
            intents = payloads(projection, "user_intent")
            turn_ids = {event.identity.turn_id for event in projection.events}
        finally:
            assistant.close()

    assert steered is not None
    kinds = [entry.get("intentKind") for entry in intents]
    assert "steering" in kinds, f"转向必须落成自己的 user_intent：{kinds}"
    assert len(turn_ids) == 1, "转向不许另起一个回合"


# ---------------------------------------------------------------- 6. 不写第二份真相
def test_the_assistant_lane_writes_no_session_journal_or_job_truth(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "note.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "single truth"))
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "store"))
        config.set("chat_agent_write_root", str(workspace))
        assert config.save() is True
        assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
        try:
            turn = assistant.submit_turn(
                "one truth",
                session_id="wiring-truth",
                turn_id="turn-truth",
                nonce="truth-1",
                verification=verification_file(target, "single truth", cwd=workspace),
            )
            turn.submit()
            view = turn.wait(timeout=90)
        finally:
            assistant.close()

        assert view.terminal_state == view_mod.TERMINAL_COMPLETED
        written = {path.name for path in config.dir.iterdir()} if config.dir.exists() else set()
        for name in ("sessions", "journal", "jobs", "plan", "usage"):
            assert name not in written, f"助手路径不该写 {name}（权威在 Harness 的 store 里）"
        assert "chat-agent-audit.jsonl" not in written
        assert (tmp_path / "store").exists(), "唯一被写到的是 Harness 的 store 根"


# ---------------------------------------------------------------- 7. 重试与不回落
def test_a_retry_with_the_same_nonce_is_the_same_submission(tmp_path):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = _write_script(tmp_path, [
            {"text": "first answer", "finishReason": "stop"},
        ])
        assistant = _assistant(tmp_path, workspace=workspace, script=script)
        try:
            first = assistant.submit_turn(
                "say something", session_id="wiring-retry", turn_id="turn-retry",
                nonce="retry-1", verification=verification_exit_zero(workspace))
            first.submit()
            view = first.wait(timeout=90)
            assert view.can_retry is False, "成功的一轮不该给重试"
            # 传输层重试：**同一份提交字节**再发一次（幂等键就是那一份载荷）。
            receipt = first.replay()
        finally:
            assistant.close()

    assert receipt.duplicate_of, "同一份提交重放必须是同一次提交（幂等）"
    assert receipt.receipt.get("receiptId") == first.receipt.get("receiptId")


def test_the_engine_is_off_by_default_and_a_missing_binary_is_a_visible_failure(
        tmp_path, monkeypatch):
    assert session_mod.engine_mode(None) == session_mod.ENGINE_OFF
    off = session_mod.HarnessAssistant(None, engine=session_mod.ENGINE_OFF)
    assert off.available() is False

    from pet import agent_headless

    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "nope" / "pet-harness.exe"))
    config = Config(base=tmp_path / "config-root")
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    lines: list[dict] = []
    with pytest.raises(agent_headless.ConfigError):
        agent_headless.run_agent(
            "no harness available", workspace=workspace, config=config,
            emit=lines.append, harness=True, timeout=5)


def test_an_approval_can_be_answered_from_the_ui_side(tmp_path):
    """界面自己答审批（不靠提交时的决策回调）：等它、看到它、答它、终态可达。

    这是面板将来那张「允许/拒绝」卡的唯一数据路径：`pending_approvals()` 给身份，
    `approve()` 用那条请求自带的 revision/digest 做第二跳。
    """
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "ui-approved.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "approved from ui"))
        assistant = _assistant(tmp_path, workspace=workspace, script=script,
                              approval="ask")
        try:
            turn = assistant.submit_turn(
                "write after the user clicks allow",
                session_id="wiring-ui-approval",
                turn_id="turn-ui-approval",
                nonce="ui-approval-1",
                verification=verification_file(target, "approved from ui", cwd=workspace),
            )
            turn.submit()
            turn.start()
            wait_until(lambda: bool(turn.pending_approvals()), timeout=60)
            request = turn.pending_approvals()[0]
            assert request.options == ("allow", "deny")
            assert request.target_digest.startswith("sha256:")
            result = turn.approve(request.request_id, "allow")
            assert result.resolved is True and result.late is False
            wait_until(lambda: turn.view().is_terminal, timeout=60)
            view = turn.view()
            decisions = [entry.get("decision")
                         for entry in payloads(turn.client.projection(turn.identity),
                                               "permission_decision")]
        finally:
            assistant.close()

    assert target.read_text(encoding="utf-8") == "approved from ui"
    assert view.terminal_state == view_mod.TERMINAL_COMPLETED
    assert view.pending_approvals == ()
    assert decisions == ["allow"]



# ---------------------------------------------------------------- 8. 默认路径
def test_a_new_turn_uses_the_harness_by_default(tmp_path, monkeypatch):
    """**默认**引擎就是 Harness（命名管道形态）：不设任何开关也能跑完一轮。

    这是"功能真的启用了"的判据：`engine_mode` 在没有显式配置、没有环境覆盖时给出
    `pipe`，而 `pipe` 这一条真的能起服务、连端点、提交、走到终态。
    """
    monkeypatch.delenv(session_mod.ENGINE_ENV, raising=False)
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "default-path.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "default path"))
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "store"))
        config.set("chat_agent_write_root", str(workspace))
        assert config.save() is True

        assert session_mod.engine_mode(config) == session_mod.ENGINE_PIPE, (
            "默认必须走 Harness（pipe），不是 off")
        assistant = session_mod.HarnessAssistant(config)
        try:
            assert assistant.transport == ("pipe" if sys.platform == "win32" else session_mod.ENGINE_STDIO)
            assert assistant.available() is True, assistant.unavailable_reason()
            turn = assistant.submit_turn(
                "write the default path note",
                session_id="wiring-default",
                turn_id="turn-default",
                nonce="default-1",
                verification=verification_file(target, "default path", cwd=workspace),
            )
            turn.submit()
            view = turn.wait(timeout=120)
        finally:
            assistant.close()

    assert view.terminal_state == view_mod.TERMINAL_COMPLETED
    assert target.read_text(encoding="utf-8") == "default path"
    assert view.body == "wrote the note"


@pytest.mark.skipif(sys.platform != "win32", reason="命名管道端到端仅 Windows")
def test_default_panel_uses_named_pipe_end_to_end(tmp_path, monkeypatch):
    """默认 AssistantPanel 配置也走 named pipe，并由 lane 的同一投影收口。"""
    monkeypatch.delenv(session_mod.ENGINE_ENV, raising=False)
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "default-panel.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "default panel"))
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "store"))
        config.set("chat_agent_write_root", str(workspace))
        config.set("assistant_harness_verify", json.dumps(["cmd", "/c", "exit", "0"]))
        assert config.save() is True

        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            lane = lane_mod.lane_for(panel)
            panel.set_input_text("write the default panel note")
            panel.send_message()
            deadline = time.monotonic() + 120
            while panel._busy and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            assert not panel._busy, f"默认面板回合没有收口：{panel.state_text()}"
            assert lane._assistant.transport == session_mod.ENGINE_PIPE
            view = lane.last_view
            assert view is not None and view.terminal_state == view_mod.TERMINAL_COMPLETED, (
                view.terminal_state if view else panel.state_text()
            )
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()

    assert target.read_text(encoding="utf-8") == "default panel"


def test_turning_the_engine_off_is_explicit_and_never_implicit(tmp_path, monkeypatch):
    """关掉必须写出来（设置页开关 / 配置键）；不写就是 Harness。"""
    monkeypatch.delenv(session_mod.ENGINE_ENV, raising=False)
    config = Config(base=tmp_path / "config-root")
    assert session_mod.engine_mode(config) == session_mod.ENGINE_PIPE
    config.set("assistant_harness_engine", False)
    assert session_mod.engine_mode(config) == session_mod.ENGINE_OFF
    config.set("assistant_harness_engine", True)
    assert session_mod.engine_mode(config) == session_mod.ENGINE_PIPE
    config.set("assistant_harness_engine", "stdio")
    assert session_mod.engine_mode(config) == session_mod.ENGINE_STDIO
    # 显式配置优先于环境覆盖（测试/排障用的那一档不会盖住用户的选择）。
    monkeypatch.setenv(session_mod.ENGINE_ENV, "off")
    assert session_mod.engine_mode(config) == session_mod.ENGINE_STDIO


class _NoProviderConfig:
    """没有服务商的配置替身（`chat_settings().active_config` 为 None）。"""

    dir = ""

    class _Settings:
        active_config = None

    def chat_settings(self):
        return self._Settings()

    def get(self, key, default=None):
        return default


def test_without_a_model_the_turn_is_refused_instead_of_using_the_test_script():
    """没有 provider 也没有脚本 provider：**拒绝提交**（不靠 Harness 那边兜底）。

    为什么必须拒：Harness 那边**没有**后备了——A11 之后"既没点名 `--provider`、也没点名
    `--script`"的启动会带着 `no model backend` 直接失败。产品这一侧先拒绝，用户拿到的才是
    一句"去设置里选个模型"，而不是一个子进程退出码。
    """
    assert session_mod.provider_cli(_NoProviderConfig()) == ((), {})
    assistant = session_mod.HarnessAssistant(_NoProviderConfig(), engine=session_mod.ENGINE_STDIO)
    try:
        assert assistant.available() is True, assistant.unavailable_reason()
        assert assistant.submit_refusal(), "没有模型时提交必须被拒"
        with pytest.raises(session_mod.HarnessUnavailable):
            assistant.submit_turn("hi", session_id="wiring-no-model", turn_id="turn-no-model")
    finally:
        assistant.close()


class _FakeProviderConfig:
    """带服务商的配置替身（**不读真实配置**：测试里不该出现任何真实凭据）。"""

    dir = ""

    class _Provider:
        base_url = "https://example.invalid/v1"
        model = "fake-model"
        api_key = "sk-test-only-not-a-real-key"
        api_key_ref = ""

    class _Settings:
        def __init__(self):
            self.active_config = _FakeProviderConfig._Provider()

    def chat_settings(self):
        return self._Settings()

    def get(self, key, default=None):
        return default


def test_the_provider_settings_reach_the_harness_without_putting_the_key_in_argv():
    """现行服务商设置 → `--provider openai --model … --base-url …`；密钥只进环境变量。"""
    args, env = session_mod.provider_cli(_FakeProviderConfig())
    assert args[:2] == ("--provider", "openai")
    assert "--model" in args and "fake-model" in args
    assert "--base-url" in args and "https://example.invalid/v1" in args
    assert session_mod.PROVIDER_KEY_ENV in args, "argv 里只出现环境变量名，不出现密钥"
    assert env.get(session_mod.PROVIDER_KEY_ENV) == "sk-test-only-not-a-real-key"
    assert "sk-test-only-not-a-real-key" not in " ".join(args), "密钥绝不许出现在 argv 里"


class _KeylessProviderConfig(_FakeProviderConfig):
    """没有任何 key 的服务商配置（`api_key_ref` 为空，钥匙串也读不出东西）。"""

    class _Provider:
        base_url = "http://127.0.0.1:18921"
        model = "fake-model"
        api_key = ""
        api_key_ref = ""

    def chat_settings(self):
        return type("S", (), {"active_config": _KeylessProviderConfig._Provider()})()

    def resolve_api_key(self, provider):
        return ""


def test_an_empty_key_is_never_invented_for_the_harness():
    """没有 key ⇒ 子进程环境里**一条都不写**，绝不编一个占位 token 顶上去。

    为什么这条必须钉住：`--api-key-env` 只是变量**名**，key 的值真的走子进程环境。
    产品这一侧只要"帮用户填一个看起来不为空的值"（`no-key`、`sk-none` 之类），
    Harness 就会把它当成真凭据，请求上带一条 `Authorization: Bearer <占位>`——端点在
    有鉴权的服务上回 401，用户看到的是"认证失败"，而真正的事实是"根本没配 key"。
    Harness 侧对空 key 的判据是"这个 provider 不存在"（`from_env` 返回 None，实测
    `pet-harness run` 直接以退出码 2 结束、一个请求都不发），所以产品只要不编值，
    空 key 就永远不会有 Authorization 头。
    """
    args, env = session_mod.provider_cli(_KeylessProviderConfig())
    assert args[:2] == ("--provider", "openai")
    assert session_mod.PROVIDER_KEY_ENV in args, "变量名照旧传（Harness 用它回答问题）"
    assert env == {}, "没 key 时不许往子进程环境里塞任何值（含空串占位）"


def test_explicit_provider_arguments_are_not_mistaken_for_no_provider():
    """显式传进来的 provider 参数同样算"有模型"，不许被判成"没有服务商"。

    判据曾经只看 `provider_cli()` 这一路有没有产出参数，于是调用方自己拼
    `--provider openai --model X`（合法接线）会被永久拒绝提交，报的却是"没有可用的
    模型服务商"。这条用例钉住"判据看的是实际 argv"。
    """
    explicit = ("--provider", "openai", "--model", "explicit-model",
                "--base-url", "https://example.invalid/v1",
                "--api-key-env", session_mod.PROVIDER_KEY_ENV)
    assistant = session_mod.HarnessAssistant(
        _NoProviderConfig(),
        engine=session_mod.ENGINE_STDIO,
        args=explicit,
        env={session_mod.PROVIDER_KEY_ENV: "sk-test-only-not-a-real-key"},
    )
    try:
        assert assistant.args[:2] == ("--provider", "openai")
        assert assistant.submit_refusal() == "", assistant.submit_refusal()
    finally:
        assistant.close()

    # 空的 `--provider`（没有值）仍然不算"有模型"。
    blank = session_mod.HarnessAssistant(
        _NoProviderConfig(), engine=session_mod.ENGINE_STDIO, args=("--provider",)
    )
    try:
        assert blank.submit_refusal(), "空值不许被当成 provider"
    finally:
        blank.close()


# ---------------------------------------------------------------- 9. 上下文映射
def test_the_sending_context_is_mapped_into_the_payload(tmp_path):
    """人设 / 授权 / 工作区 / 记忆 / 历史 / 附件正文都进了提交载荷，且**字节可证**。"""
    with isolated(tmp_path):
        from pet.assistant import harness_context as ctx_mod
        from pet.assistant import session as session_view
        from pet.chat.models import ChatMessage
        from pet.harness_client import payload_digest

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "context.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "context truth"))

        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "store"))
        config.set("chat_agent_write_root", str(workspace))
        config.set("assistant_persona", "你是大肥鱼，说话直接。")
        assert config.save() is True
        Session = type("Session", (), {})
        session = Session()
        session.session_id = "ctx-session"
        session.character_id = session_view.character_id()
        session.messages = [ChatMessage("user", "先看一遍报告"),
                            ChatMessage("assistant", "看过了，报告有三处要改")]
        session.summary = {}

        Attachment = type("Attachment", (), {})
        attachment = Attachment()
        attachment.prompt = "附件正文：第三段写错了。"
        attachment.images = [{"type": "image_url",
                             "image_url": {"url": "data:image/png;base64,AAA"}}]

        assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
        try:
            turn = assistant.submit_turn(
                "把报告改一遍",
                session_id="wiring-context",
                turn_id="turn-context",
                nonce="context-1",
                verification=verification_file(target, "context truth", cwd=workspace),
                session=session,
                attachment=attachment,
            )
            context = turn.context
            payload = dict(turn.submission.payload)
            receipt = turn.submit()
            view = turn.wait(timeout=90)
            projection = turn.client.projection(turn.identity)
            intents = payloads(projection, "user_intent")
        finally:
            assistant.close()

    text = context.text
    # 人设、安全段、时间块、历史、本轮请求、附件正文都在里面。
    assert "你是大肥鱼" in text
    assert "【任务安全规则】" in text
    assert "【时间信息】" in text
    assert "【对话历史】" in text and "先看一遍报告" in text
    assert "【本轮请求】" in text and "把报告改一遍" in text
    assert "附件正文：第三段写错了。" in text
    # 每段字符数与正文自洽（报告与测试都按它对齐"映射了什么"）。
    assert context.sections == tuple(
        (name, len(chunk)) for name, chunk in (
            (ctx_mod.SECTION_SYSTEM, context.system),
            (ctx_mod.SECTION_HISTORY, context.history),
            (ctx_mod.SECTION_USER, context.user),
        ))
    assert context.digest == ctx_mod.digest_of(text)
    # 图像无法用线缆表达：必须**说出来**，不许静默丢。
    assert [item["kind"] for item in context.unmapped] == [ctx_mod.UNMAPPED_IMAGE]
    # 结构化副本与正文同一批事实（R1 打开结构化上下文时可直接用）。
    assert payload["context"]["version"] == "assistant-context-v1"
    assert payload["context"]["digest"] == context.digest
    assert payload["context"]["unmapped"][0]["count"] == 1
    # 字节级证据：Harness 记下的 payloadDigest 与我们发出去的那份**完全一致**。
    assert receipt.receipt.get("payloadDigest") == payload_digest(payload)
    assert intents and intents[0].get("payloadDigest") == payload_digest(payload)
    assert view.terminal_state == view_mod.TERMINAL_COMPLETED


def test_a_continuation_carries_the_previous_facts_and_forbids_replay(tmp_path):
    """「继续」那一段：上一轮的终态、工具行与"不要重放"都在交给模型的事实里。"""
    with isolated(tmp_path):
        from pet.assistant import harness_context as ctx_mod

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "cont.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "cont truth"))
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "store"))
        config.set("chat_agent_write_root", str(workspace))
        assert config.save() is True
        assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
        try:
            turn = assistant.submit_turn(
                "write the cont note",
                session_id="wiring-continue",
                turn_id="turn-continue",
                nonce="continue-1",
                verification=verification_file(target, "cont truth", cwd=workspace),
            )
            turn.submit()
            view = turn.wait(timeout=90)
        finally:
            assistant.close()

    continuation = ctx_mod.continuation_text(view)
    assert "上一轮终态：completed" in continuation
    assert "fs.write" in continuation, "要继续就得知道上一轮动过哪个工具"
    assert "不要" in continuation and "重复执行" in continuation
    assert "副作用" not in continuation, "没有未知副作用时不许吓唬用户"


def test_retry_and_continue_reuse_the_same_session_and_branch(tmp_path):
    """重试/继续都在**同一个** (session, branch) 上新开一轮；不是新会话、不是新分支。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "reuse.txt"
        script = _write_script(tmp_path, _tool_then_text(target, "reuse truth"))
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "store"))
        config.set("chat_agent_write_root", str(workspace))
        assert config.save() is True
        assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
        try:
            first = assistant.submit_turn(
                "write the reuse note", session_id="wiring-reuse", turn_id="turn-reuse",
                nonce="reuse-1", verification=verification_exit_zero(workspace))
            first.submit()
            first.wait(timeout=90)
            retried = assistant.submit_turn(
                "write the reuse note", session_id="wiring-reuse", turn_id="turn-reuse",
                nonce="reuse-1:retry1", verification=verification_exit_zero(workspace))
            receipt = retried.submit()
            assert retried.identity.key == first.identity.key, "重试必须落在同一个会话/分支"
            assert receipt.duplicate_of is None, "重试是新一轮（新 nonce），不是幂等重放"
            retried.wait(timeout=90)
        finally:
            assistant.close()


# ------------------------------------------------- 配置里的 harness 档位要真的生效
def test_the_harness_switches_survive_a_config_file_round_trip(tmp_path):
    """`assistant_harness_*` 写进配置文件必须被读回来（否则整条开关链是死的）。

    缺陷形态（2026-11-13 D4 打包实测）：`pet/assistant/module.toml` 声明了这几个配置键、
    `harness_session` 也在读它们，但 `Config._initial_data()` 里没有默认值 ⇒ `reload()`
    把文件里这些键**整片丢掉**（未知键一律不入 data）。后果不是"默认值"而是"开关不存在"：
    用户/我们自己把 `assistant_harness_args: ["--allow-interpreters"]` 写进 config.json，
    子进程 argv 里一个都没有，`exec.run python …` 的硬闸门永远 Ask——而 headless 没有
    回答面，于是工具 `not_started`，模型只能反复重写文件直到回合失败。
    """
    from pet.config import APP_DIR_NAME

    base = tmp_path / "appdata"
    config_dir = base / APP_DIR_NAME
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps({
            "assistant_harness_engine": "stdio",
            "assistant_harness_args": ["--allow-interpreters"],
            "assistant_harness_root": str(tmp_path / "store"),
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    config = Config(base=str(base))

    assert session_mod.engine_mode(config) == "stdio"
    assert list(session_mod.extra_args(config)) == ["--allow-interpreters"]
    assert str(session_mod.harness_root(config)).startswith(str(tmp_path / "store"))


def test_allow_interpreters_is_explicit_and_never_dropped_the_provider():
    """解释器无人值守执行**只由显式 `--allow-interpreters` 开启**，且不许挤掉 provider。

    为什么这是产品缺陷而不是配置问题：harness 把 `exec.run python …` 判成
    `noninteractive_default_deny`（硬护栏 `HG-EXEC-INTERPRETER` 恒 Ask），headless 没有
    回答面 ⇒ 工具 `not_started`，模型只能反复重写文件（2026-11-13 D4 打包实测：11 次
    模型请求、产物为空、回合 33 s 后 `HarnessTransportClosed`）。
    生产标准把这条钉成"只由显式开关开启、其他硬闸门不得被连带放行"，所以 `allow` 档
    **不**隐式放行，产品命令行必须自己提供这个显式开关。

    同一条必过项：加旗标不能把 provider 参数挤掉——`explicit_args` 一旦非空，
    `HarnessAssistant` 就不再拼 provider，那会从"跑不了工具"变成"没有模型"。
    """
    config = _FakeProviderConfig()
    explicit = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_STDIO, approval="allow",
        allow_interpreters=True)
    allow_only = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_STDIO, approval="allow")
    try:
        assert "--allow-interpreters" in explicit.args
        assert "--allow-interpreters" not in allow_only.args, "allow 档不得隐式放行解释器"
        assert explicit.args[:2] == ("--provider", "openai"), explicit.args
        assert session_mod.PROVIDER_KEY_ENV in explicit.args
        assert not explicit.submit_refusal(), "加了旗标之后仍然必须能提交（provider 没被挤掉）"
    finally:
        explicit.close()
        allow_only.close()


def test_headless_forwards_allow_interpreters_only_when_the_flag_is_given(monkeypatch, tmp_path):
    """headless 把 CLI 的显式开关原样交给 HarnessAssistant；不看 approval 档猜。"""
    from pet import agent_headless

    seen: list[dict] = []

    class _Recorder:
        def __init__(self, config, **kwargs):
            seen.append(kwargs)

        def available(self):
            return False

    monkeypatch.setattr(session_mod, "HarnessAssistant", _Recorder)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    for tier, flag, expected in (("allow", True, True), ("allow", False, False),
                                 ("ask", True, True), ("deny", False, False)):
        # 替身 `available()` 恒为 False ⇒ 构造完成后立刻以"Harness 不可用"退出。
        with pytest.raises(agent_headless.ConfigError):
            agent_headless._run_agent_harness(
                "ping", workspace=str(workspace), config=_FakeProviderConfig(),
                approval=tier, allow_interpreters=flag)
        assert seen[-1].get("allow_interpreters") is expected, (tier, flag, seen[-1])


def test_cli_exposes_the_interpreter_switch_and_rejects_unknown_flags():
    """`--allow-interpreters` 是产品命令行的一等参数（不是只能改配置文件的暗门）。"""
    from pet import agent_headless

    parsed = agent_headless._parse_agent_args(
        ["--agent", "x", "--workspace", "ws", "--harness",
         "--harness-approval", "allow", "--allow-interpreters"])
    assert parsed.allow_interpreters is True
    assert parsed.harness_approval == "allow"
    plain = agent_headless._parse_agent_args(["--agent", "x"])
    assert plain.allow_interpreters is False
    with pytest.raises(agent_headless.ConfigError):
        agent_headless._parse_agent_args(["--agent", "x", "--allow-interpreters=1"])
