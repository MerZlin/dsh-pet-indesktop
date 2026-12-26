# -*- coding: utf-8 -*-
"""「对话记忆」开关必须同时约束产品上下文和执行引擎的记忆注入。

用户可见的开关只有一个：`chat_memory_enabled`。它以前只门控产品侧
`harness_context` 的几段（角色命中 / 纪要），而引擎侧 `pet-harness` 仍然无条件把
store 里的 user/workspace/persona 事实注入 system——于是关掉开关后模型照样"记得"。

本文件钉三件事：

1. 开关关闭时，启动 argv 才带 `--memory off`；开启或缺键（旧连接）时**不带**，
   argv 与接线之前逐字节相同。
2. 开关在会话中途翻转，下一个回合必须换一条连接（`serve` 的启动事实不会自己变）。
3. 关掉记忆不等于关掉短期上下文：本轮对话历史仍然进请求。
"""

from __future__ import annotations

import types

from pet.assistant import harness_context
from pet.assistant import harness_session as session_mod
from pet.config import Config


def _config(tmp_path, *, memory=None):
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    if memory is not None:
        config.set("chat_memory_enabled", memory)
    return config


def _fake_client_factory(opened):
    class _FakeClient:
        failure = None
        consumer_busy = False

        def close(self):
            pass

    def factory(*args, **kwargs):
        opened.append(dict(kwargs))
        return _FakeClient()

    return factory


def _assistant(tmp_path, config, opened):
    return session_mod.HarnessAssistant(
        config,
        engine=session_mod.ENGINE_PIPE,
        root=tmp_path / "harness-store",
        workspace=tmp_path / "workspace",
        script=tmp_path / "script.json",
        client_factory=_fake_client_factory(opened),
    )


def test_the_engine_is_told_only_when_the_switch_is_off(tmp_path):
    opened: list[dict] = []
    off = _assistant(tmp_path, _config(tmp_path, memory=False), opened)
    on = _assistant(tmp_path, _config(tmp_path, memory=True), opened)
    unstated = _assistant(tmp_path, _config(tmp_path), opened)
    try:
        off.client()
        on.client()
        unstated.client()
    finally:
        for assistant in (off, on, unstated):
            assistant.close()

    args = tuple(opened[0]["extra_args"])
    assert "--memory" in args and args[args.index("--memory") + 1] == "off", args
    assert "--memory" not in opened[1]["extra_args"], opened[1]["extra_args"]
    # 旧连接（磁盘上没有这一键）默认开启：不因升级而失去记忆。
    assert "--memory" not in opened[2]["extra_args"], opened[2]["extra_args"]


def test_an_explicit_connection_declaration_wins_over_the_setting(tmp_path):
    config = _config(tmp_path, memory=False)
    pinned = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_PIPE, root=tmp_path / "store",
        workspace=tmp_path / "workspace", script=tmp_path / "script.json",
        args=("--memory", "on"))
    # 显式 argv 已经表过态：产品不再叠第二次，也不拿设置去改它。
    assert pinned.args.count("--memory") == 1
    assert pinned.args[pinned.args.index("--memory") + 1] == "on"

    inherited = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_PIPE, root=tmp_path / "store",
        workspace=tmp_path / "workspace", script=tmp_path / "script.json",
        args=("--exec-tier", "workspace"))
    # 显式 argv 没有点名记忆：设置仍然是权威，追加一次 `off`。
    assert inherited.args.count("--memory") == 1
    assert inherited.args[inherited.args.index("--memory") + 1] == "off"


def test_flipping_the_switch_recycles_the_connection(tmp_path):
    opened: list[dict] = []
    config = _config(tmp_path, memory=True)
    assistant = _assistant(tmp_path, config, opened)
    try:
        assistant.client()
        assert len(opened) == 1
        assert "--memory" not in opened[0]["extra_args"], opened[0]["extra_args"]

        config.set("chat_memory_enabled", False)
        assert assistant.apply_capability_policy() is True
        assistant.client()
        assert len(opened) == 2, "记忆关了，连接却没有换（引擎仍按旧态注入）"
        args = tuple(opened[1]["extra_args"])
        assert "--memory" in args and args[args.index("--memory") + 1] == "off", args

        # 什么都不改时不许白换连接。
        assert assistant.apply_capability_policy() is False
        assistant.client()
        assert len(opened) == 2

        config.set("chat_memory_enabled", True)
        assert assistant.apply_capability_policy() is True
        assistant.client()
        assert len(opened) == 3, "记忆重新打开，连接也必须换回带记忆的启动"
        assert "--memory" not in opened[2]["extra_args"], opened[2]["extra_args"]
    finally:
        assistant.close()


def test_memory_off_keeps_the_short_term_conversation(tmp_path):
    message = types.SimpleNamespace
    history = [
        message(role="user", content="第一轮问题", created_at=None, message_id="m1"),
        message(role="assistant", content="第一轮答复", created_at=None, message_id="m2"),
    ]
    context = harness_context.build(
        _config(tmp_path, memory=False), user_text="第二轮问题", history=history)

    assert "第一轮问题" in context.history
    assert "第一轮答复" in context.history
    assert "第一轮问题" in context.text and "第二轮问题" in context.text
    assert context.structured["historyMessages"] == 2
    # 产品侧不注入记忆快照（这一段的唯一来源是引擎，而引擎已被关掉）。
    assert context.structured["memoryChars"] == 0
