# -*- coding: utf-8 -*-
"""B1：`pet-harness serve` 的启动命令只有**一个**装配点（`.argv.serve_argv`）。

问题形状（`B1`）：`pet/harness_client/transport.py` 的 `StdioTransport.argv()` 与
`pet/harness_client/supervisor.py` 的 `_spawn_and_attach` 各拼一遍同一串 flag。两份实现在
同一条命令上本来就有细小差异（profile 必选/可选、`extra` 有没有逐项 `str()`），而"少一个
flag / 顺序换了"在真机上只表现为"起不来"或"起了另一个实例"——两种症状都不指向那行代码。

判据：

1. **形状**：两种传输的 argv 逐项等于它们各自合批前的那串（stdio 多 `--stdio`，位置在子
   命令之后；`--root` 紧跟其后；`--profile` 在 `--workspace`/`--script`/`--approval` 之前；
   `extra` 整段在最后）。这不是"随便一种合理顺序"：`--approval`、`--script` 都有既有用例
   按位置/名字读，换顺序就是换命令。
2. **可选 flag**：空串与 `None` 都等于"没说过"；`--workspace ""` 那种"空值也是值"的形状
   不许出现（合批前两处都是"有值才出现"）。
3. **profile 必选性只差在管道档**：stdio 可以不带（一个 store 根只有一个服务），管道档
   不带就抬错——端点名由它派生，没有 profile 的进程连不回来。
4. **互斥保持不动**：`--script` 与 `--provider` 是调用方的事（`HarnessAssistant` 只放一段），
   装配点是**原样**把它们送到末尾，不重排、不合并、不替调用方裁决。`--auth-mode none`
   与 `--api-key-env` 的互斥同理由 `provider_cli_detail` 决定（`tests/test_assistant_local_auth_none.py`
   钉住），这里只要求它整段原样到达。
5. **单点**：`pet/harness_client/` 下再出现一份 argv 拼装就红（V11 的静态判据）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from pet.assistant import harness_session as session_mod
from pet.harness_client import serve_argv
from pet.harness_client.transport import StdioTransport

PKG = Path(session_mod.__file__).resolve().parent.parent / "harness_client"


def test_the_pipe_shape_is_the_one_the_supervisor_used_to_build(tmp_path):
    """管道档：`serve --root <root> --profile <id> ...`（没有 `--stdio`）。"""
    argv = serve_argv(
        "pet-harness.exe", tmp_path / "store",
        profile="profile:local",
        workspace=tmp_path / "ws",
        script=tmp_path / "script.json",
        approval="allow",
        extra=("--provider", "openai", "--model", "m"),
        stdio=False,
    )
    assert argv == [
        "pet-harness.exe", "serve",
        "--root", str(tmp_path / "store"),
        "--profile", "profile:local",
        "--workspace", str(tmp_path / "ws"),
        "--script", str(tmp_path / "script.json"),
        "--approval", "allow",
        "--provider", "openai", "--model", "m",
    ], argv


def test_the_stdio_shape_is_the_one_the_transport_used_to_build(tmp_path):
    """stdio 档：`--stdio` 在子命令之后、`--root` 之前，其余与管道档同序。"""
    argv = serve_argv(
        "pet-harness.exe", tmp_path / "store",
        profile="profile:local",
        workspace=tmp_path / "ws",
        script=tmp_path / "script.json",
        approval="allow",
        stdio=True,
    )
    assert argv == [
        "pet-harness.exe", "serve", "--stdio",
        "--root", str(tmp_path / "store"),
        "--profile", "profile:local",
        "--workspace", str(tmp_path / "ws"),
        "--script", str(tmp_path / "script.json"),
        "--approval", "allow",
    ], argv


def test_an_absent_optional_flag_is_absent_instead_of_empty(tmp_path):
    """没给的 flag **不出现**：`serve` 那边"不带"与"带一个空值"不是一回事。"""
    argv = serve_argv("pet-harness.exe", tmp_path / "store", profile="p", stdio=True)
    assert argv == [
        "pet-harness.exe", "serve", "--stdio", "--root", str(tmp_path / "store"),
        "--profile", "p",
    ], argv
    # 空串同样算"没说过"（两处合批前都是 `if approval:` / `if profile:`）。
    again = serve_argv(
        "pet-harness.exe", tmp_path / "store", profile="p", approval="", stdio=True)
    assert again == argv, again


def test_stdio_may_omit_the_profile_and_the_pipe_transport_may_not(tmp_path):
    """profile 必选性只在管道档成立：管道端点名由它派生，缺了就起一个连不回来的进程。"""
    assert serve_argv("bin", tmp_path, stdio=True) == [
        "bin", "serve", "--stdio", "--root", str(tmp_path)], "stdio 档可以不点名 profile"
    with pytest.raises(ValueError) as raised:
        serve_argv("bin", tmp_path, stdio=False)
    assert "profile" in str(raised.value), raised.value


def test_extra_fragments_arrive_untouched_and_stringified(tmp_path):
    """provider 那一段原样到末尾（顺序不重排），非字符串按 `str()` 收口。"""
    extra = (
        "--provider", "anthropic", "--model", "claude", "--base-url", "https://x/v1",
        "--auth-mode", "none", "--workspace-id", "ws-1", "--max-tokens", Path("2048"),
    )
    argv = serve_argv("bin", tmp_path, profile="p", extra=extra, stdio=False)
    assert argv[-len(extra):] == [str(item) for item in extra], argv
    assert argv[-1] == "2048", f"非字符串的附加参数没有按 str() 收口：{argv}"
    # 认证方式那一段不做二次判断：`--auth-mode none` 在位时 `--api-key-env` 由 provider
    # 那一侧决定不出现（`tests/test_assistant_local_auth_none.py`），这里只要求原样到达。
    assert "--auth-mode" in argv and "none" in argv, argv


def test_a_script_and_a_provider_are_never_put_into_one_argv_by_the_product(tmp_path):
    """互斥是调用方的裁决，装配点不替它改主意，也不许自己再拼一段进来。

    两条来源各自只产出一种（脚本 provider 只给 `--script`，设置里的 provider 只给
    `--provider`），`HarnessAssistant` 按"显式 argv > 脚本 provider > 设置里的 provider"
    只取一段。判据直接看这两条来源，不看文案。
    """
    assistant = session_mod.HarnessAssistant(
        None,
        engine=session_mod.ENGINE_STDIO,
        root=tmp_path / "store",
        workspace=tmp_path / "ws",
        script=tmp_path / "script.json",
        approval="allow",
        args=(),
    )
    script_argv = serve_argv(
        "bin", assistant.root,
        profile=assistant.profile_id,
        workspace=assistant.workspace,
        script=assistant.script,
        approval=assistant.approval,
        extra=assistant.args,
        stdio=True,
    )
    assert "--script" in script_argv, script_argv
    assert "--provider" not in script_argv, (
        f"脚本 provider 形态里混进了真实 provider：{script_argv}")
    # 设置里的 provider 那一段（`provider_cli_detail`）从不产出 `--script`。
    assert "--script" not in session_mod.provider_cli_detail(None)[0]


def test_the_stdio_transport_delegates_to_the_single_builder(tmp_path):
    """`StdioTransport.argv()` 就是同一个函数的结果（不是"长得像"）。"""
    transport = StdioTransport(
        "pet-harness.exe",
        tmp_path / "store",
        profile_id="profile:local",
        script=tmp_path / "script.json",
        approval="allow",
        workspace=tmp_path / "ws",
        extra_args=("--provider", "openai"),
    )
    assert transport.argv() == serve_argv(
        "pet-harness.exe",
        tmp_path / "store",
        profile="profile:local",
        workspace=tmp_path / "ws",
        script=tmp_path / "script.json",
        approval="allow",
        extra=("--provider", "openai"),
        stdio=True,
    )


# --------------------------------------------------------------- 5 单点（V11）
def test_only_one_module_assembles_the_serve_argv():
    """`pet/harness_client/` 下的 argv 拼装点 = 1（V11）。

    判据用那两条 flag 的**字面量**做记号：谁在一个传输里重新拼起 argv，就必然要写出
    `"--script"` / `"--root"`，这里立刻红。装配模块自己只有一处（常量定义）。
    """
    for name in ("transport.py", "supervisor.py"):
        source = (PKG / name).read_text(encoding="utf-8")
        for marker in ('"--script"', '"--root"', '"--profile"'):
            assert marker not in source, (
                f"{name} 里又出现了一份 argv 拼装（{marker}）：装配只许在 argv.py")
        assert "serve_argv(" in source, f"{name} 没有走唯一的装配点"

    builder = (PKG / "argv.py").read_text(encoding="utf-8")
    assert builder.count('"--script"') == 1, "装配点里 `--script` 只该出现一次（常量定义）"
    assert builder.count('"--root"') == 1, "装配点里 `--root` 只该出现一次（常量定义）"
