# -*- coding: utf-8 -*-
"""Product launch and real stdio regression for one-turn goal continuation."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import serve_argv  # noqa: E402

from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)

HARNESS_BINARY = harness_binary()

OLD_ENGINE_REQUESTS = 32


def _flag_value(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def _config(tmp_path: Path, *, stated: str = "") -> Config:
    """一份真的产品配置（写根/store 都在 tmp 里，脚本 provider 不联网）。"""
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", "stdio")
    config.set("assistant_harness_verify", "off")
    config.set("assistant_harness_approval", "allow")
    config.set("chat_agent_write_root", str(tmp_path / "workspace"))
    config.set("assistant_harness_root", str(tmp_path / "store"))
    config.set("assistant_harness_script", str(tmp_path / "script.json"))
    if stated:
        config.set("assistant_harness_args", stated)
    return config


def _launch_argv(tmp_path: Path, *, stated: str = "") -> list[str]:
    """产品**真实**的启动命令：`HarnessAssistant` 的构造 + 唯一的 `serve_argv` 装配点。

    不手写任何 flag：预算那一段是 `budget_args` 翻译的，这里只读结果。
    """
    assistant = session_mod.HarnessAssistant(
        _config(tmp_path, stated=stated),
        root=tmp_path / "store",
        workspace=tmp_path / "workspace",
        engine=session_mod.ENGINE_STDIO,
    )
    try:
        return serve_argv(
            "pet-harness.exe",
            assistant.root,
            profile=assistant.profile_id,
            workspace=assistant.workspace,
            script=assistant.script,
            approval=assistant.approval,
            extra=assistant.args,
            stdio=True,
        )
    finally:
        assistant.close()


def test_the_real_launch_argv_carries_the_product_turn_budget(tmp_path):
    argv = _launch_argv(tmp_path, stated="--turn-checkpoints")
    assert argv.count("--turn-checkpoints") == 1
    assert session_mod.budget_args()[0] == "--turn-checkpoints"
    assert "--resource-budget" in _launch_argv(tmp_path)
    assert "--max-requests" not in argv
    assert "--budget-tokens" not in argv
    assert "--max-wall-clock-ms" not in argv, "产品默认不注入墙钟上限"
    assert not any(token.startswith("--max-wall-clock-ms=") for token in argv), argv
    assert "--script" in argv


def test_a_stated_ceiling_is_not_overwritten_by_the_product_default(tmp_path):
    argv = _launch_argv(tmp_path, stated="--max-requests 1 --max-wall-clock-ms=900 --budget-tokens 1000")
    assert _flag_value(argv, "--max-requests") == "1"
    assert "--max-wall-clock-ms=900" in argv
    assert "--max-wall-clock-ms" not in argv
    assert _flag_value(argv, "--budget-tokens") == "1000"
    spaced = _launch_argv(tmp_path, stated="--max-wall-clock-ms 900")
    assert _flag_value(spaced, "--max-wall-clock-ms") == "900"
    equals_argv = _launch_argv(tmp_path, stated="--max-requests=7")
    assert "--max-requests=7" in equals_argv
    assert equals_argv.count("--max-requests") == 0
    assert not hasattr(session_mod, "TURN_MAX_REQUESTS")


def test_budget_args_leaves_request_and_wall_ceilings_to_the_harness_by_default():
    args = session_mod.budget_args()
    assert args[0] == "--turn-checkpoints"
    assert "--max-requests" not in args
    assert "--max-wall-clock-ms" not in args
    assert not any(token.startswith("--max-wall-clock-ms=") for token in args)
    stated = session_mod.budget_args(("--max-requests", "1"))
    assert "--max-requests" not in stated
    stated_equals = session_mod.budget_args(("--max-requests=1",))
    assert "--max-requests" not in stated_equals


def _forty_step_script():
    """40 次 `plan.update` 工具轮 + 一次收尾：旧默认（32）下必然停在 `budget_user_limit`。

    每一轮的参数都不同（推进到第 i 步）：同一份调用连发 40 次会先撞上
    `budget_repeat_fingerprint`（同一个调用重复太多次），那不是这一条要证明的维度。
    """
    turns = [
        {"text": "还有工作没做。", "finishReason": "stop"},
        {"text": '{"status":"continue","reason":"还有步骤","next_step":"继续下一步"}', "finishReason": "stop"},
    ]
    for index in range(40):
        turns.append({"toolCalls": [{"name": "plan.update", "arguments": {"items": [
            {"text": f"第 {index + 1} 步", "status": "in_progress"}]}}],
            "finishReason": "tool_use"})
    turns.append({"text": "四十步都走完了。", "finishReason": "stop"})
    turns.append({"text": '{"status":"done","reason":"四十步已读回"}', "finishReason": "stop"})
    return turns


def _count(events, category: str) -> int:
    return sum(1 for event in events if str(getattr(event, "category", "")) == category)


def _run_forty_steps(tmp_path: Path, *, stated: str = ""):
    """真引擎 + 脚本化 provider，**产品真实启动参数**：跑一份 40 步脚本，返回读数。

    argv 不手写：`HarnessAssistant` 按配置拼出 `assistant.args`（预算那一段就在里面），
    再由传输层唯一的装配点（`HarnessClient.open_stdio` → `serve_argv`）起 `serve`。
    """
    from pet.harness_client import HarnessClient, Submission

    from tests.test_harness_client_support import child_env, make_identity

    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        script = write_script(tmp_path, _forty_step_script())
        config = _config(tmp_path, stated=f"--turn-checkpoints {stated}")
        config.set("assistant_harness_script", str(script))
        assert config.save() is True

        assistant = session_mod.HarnessAssistant(
            config, root=tmp_path / "store", workspace=workspace,
            engine=session_mod.ENGINE_STDIO,
        )
        client = HarnessClient.open_stdio(
            str(assistant.root), env=child_env(tmp_path), script=assistant.script,
            approval=assistant.approval, workspace=str(assistant.workspace),
            backend_id="backend:local-harness", extra_args=list(assistant.args))
        try:
            identity = make_identity("session:turn-budget")
            client.attach(identity, want_diagnostics=True)
            client.submit(Submission(identity, "submission:forty-steps", {"text": "干四十步"}))
            terminal = client.wait_for_terminal(identity, timeout=180)
            projection = client.projection(identity)
            events = projection.events
            return {
                "argv": tuple(assistant.args),
                "terminal": terminal.terminal_state,
                "codes": [str(entry.get("code")) for entry in
                          (terminal.payload.get("reasonCodes") or ())],
                "requests": _count(events, "model_message"),
                "tools": _count(events, "tool_result"),
                "terminals": _count(events, "turn_terminal"),
                "body": str(getattr(projection, "model_text", "") or "").strip(),
                "checkpoint": projection.diagnostic_note,
            }
        finally:
            client.close()
            assistant.close()


@pytest.mark.skipif(HARNESS_BINARY is None, reason="pet-harness is not built on this machine")
def test_a_forty_step_turn_runs_on_the_product_budget(tmp_path):

    read = _run_forty_steps(tmp_path)
    assert "--max-requests" not in read["argv"], read["argv"]
    assert read["requests"] == 42, read  # Two proposed answers, plus forty tool requests.
    assert read["terminals"] == 1, read
    assert read["tools"] == 40, read
    assert read["terminal"] != "budget_exhausted", read
    assert "budget_user_limit" not in read["codes"], read
    assert read["body"] == "四十步都走完了。", read
    assert "四十步已读回" in read["checkpoint"], read


@pytest.mark.skipif(HARNESS_BINARY is None, reason="pet-harness is not built on this machine")
def test_the_same_script_stops_at_the_old_engine_default(tmp_path):
    read = _run_forty_steps(tmp_path, stated=f"--max-requests {OLD_ENGINE_REQUESTS}")
    assert read["requests"] <= OLD_ENGINE_REQUESTS + 2, read
    assert read["terminal"] == "budget_exhausted", read
    assert "budget_user_limit" in read["codes"], read


def test_the_auto_continue_switch_is_the_turn_budget_mode_and_the_copy_says_so(tmp_path):
    """这一枚目标开关同时决定引擎的单轮预算口径——必须在设置文案里说清（审计 P6）。

    它不是"目标自己的一套预算"（goal budget 只有引擎记录那一份）：`--turn-checkpoints`
    与 `--resource-budget` 选的是**单轮**的资源口径，进程级、每轮都一样。所以产品能做的
    是把这层耦合写成事实（而不是藏在一个叫 `enabled(config)` 的调用里），这条用例两个
    方向都钉住：开关真的会切模式 + 设置文案真的说了这件事。
    """
    from pet.assistant import settings_copy

    def mode(value):
        config = Config(base=tmp_path / f"config-{value}")
        config.set("assistant_goal_autocontinue", value)
        return session_mod.with_budget_args((), config)

    on, off = mode(True), mode(False)
    assert "--turn-checkpoints" in on, on
    assert "--resource-budget" not in on, on
    assert "--resource-budget" in off, off
    assert "--turn-checkpoints" not in off, off
    # 开关只切口径：两边都不注入墙钟，显式写明的墙钟在两条路径都保留。
    assert "--max-wall-clock-ms" not in on and "--max-wall-clock-ms" not in off
    assert not any(token.startswith("--max-wall-clock-ms=") for token in (*on, *off))
    explicit = ("--max-wall-clock-ms=900",)
    wall_cfg = Config(base=tmp_path / "config-wall")
    assert "--max-wall-clock-ms=900" in session_mod.with_budget_args(explicit, wall_cfg)
    assert session_mod.budget_args(("--turn-checkpoints", *explicit)) == ()
    desc = settings_copy.EXEC_AUTO_GOAL_DESC
    assert "预算" in desc and "检查点" in desc and "资源预算" in desc, desc
