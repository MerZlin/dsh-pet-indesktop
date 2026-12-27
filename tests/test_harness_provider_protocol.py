# -*- coding: utf-8 -*-
"""N05：产品设置里的"协议"要真的决定 Harness 收到哪个 `--provider`。

修的是什么：`pet/assistant/harness_session.py` 的 `provider_cli_detail` 过去写死
`--provider openai`。用户在设置里把 base_url 指到 Anthropic / Gemini / Responses 端点时，
harness 仍按 OpenAI chat 的线格式发请求——请求打到一个不认这套协议的端点上，而失败原因
看不出是"配置里的协议选错了"。

契约：Harness 的 `--provider` 认四个值（`crates/pet-harness/src/main.rs:398-401`：
openai→openai_chat、anthropic→anthropic_messages、gemini→gemini_generate_content、
responses→openai_responses）。产品侧对应的是 `pet/chat/models.py` 的 `HARNESS_PROTOCOLS`。

三条不许自欺的判据在这里钉住：

1. **旧配置一字不变**：没写过 `protocol` 的 `config.json` 读回就是 `openai`，而且
   `to_dict()` 不把它落盘——否则每个没选过协议的用户，配置文件都会多出一个键；
2. **不猜**：非法值按 `openai` 处理，不许靠 `chat_path` 之类去猜成别的协议（猜错就是
   一整轮请求发到不认这套协议的端点上）；
3. **传到位**：`provider_cli_detail` 产出的 argv 里 `--provider` 的值就是配置里的协议。
"""

from __future__ import annotations

import os

import pytest

from pet.assistant import harness_session as session_mod
from pet.chat.models import HARNESS_PROTOCOLS, ProviderConfig


class _Settings:
    def __init__(self, provider):
        self.active_config = provider


class _Config:
    """`provider_cli_detail` 只用到这两个入口（外加读写根用的 `get`）。"""

    def __init__(self, provider, write_root=""):
        self._provider = provider
        self._write_root = write_root

    def chat_settings(self):
        return _Settings(self._provider)

    def resolve_api_key(self, provider):
        return "test-key"

    def get(self, key, default=None):
        if key == "chat_agent_write_root":
            return self._write_root
        return default


def _argv_provider(argv):
    """argv 里 `--provider` 后面的那个值；没有就给 None（比 IndexError 好读）。"""
    argv = list(argv)
    if "--provider" not in argv:
        return None
    index = argv.index("--provider")
    return argv[index + 1] if index + 1 < len(argv) else None


def _argv_value(argv, flag):
    """argv 里某个 flag 的值；没有这个 flag 就给 None（"没传"与"传了空串"要分开）。"""
    tokens = [str(item) for item in argv]
    if flag not in tokens:
        return None
    index = tokens.index(flag)
    return tokens[index + 1] if index + 1 < len(tokens) else ""


def test_a_config_written_before_this_batch_still_means_openai():
    """旧配置：没有 protocol 键 → openai，且不落盘（文件形状不变）。"""
    provider = ProviderConfig.from_dict("legacy", {
        "base_url": "https://api.deepseek.com",
        "chat_path": "/v1/chat/completions",
        "model": "deepseek-v4-flash",
    })
    assert provider.protocol == "openai"
    assert "protocol" not in provider.to_dict(), \
        "没选过协议的用户，配置文件不许因此多出一个键"


@pytest.mark.parametrize("protocol", HARNESS_PROTOCOLS)
def test_every_protocol_survives_a_save_and_a_reload(protocol):
    """四个协议各自保存→读回都是自己，并且真的落盘（非默认值才写）。"""
    provider = ProviderConfig.from_dict("p", {"protocol": protocol, "model": "m"})
    assert provider.protocol == protocol
    stored = provider.to_dict()
    if protocol == "openai":
        assert "protocol" not in stored, "默认值不落盘"
    else:
        assert stored.get("protocol") == protocol
    again = ProviderConfig.from_dict("p", stored)
    assert again.protocol == protocol, "存下去再读回来必须是同一个协议"


@pytest.mark.parametrize("given", ["", "nonsense", "OpenAI-Compat", None, 123])
def test_an_unknown_protocol_is_openai_and_never_a_guess(given):
    """非法值一律 openai：不猜成别的协议，也不把非法值传下去。"""
    raw = {"model": "m"}
    if given is not None:
        raw["protocol"] = given
    provider = ProviderConfig.from_dict("p", raw)
    # "openai-compat" 这种写法按小写比对后仍不是合法值 → openai（不是 "openai-compat"）。
    assert provider.protocol == "openai"


@pytest.mark.parametrize("protocol", HARNESS_PROTOCOLS)
def test_the_protocol_is_what_reaches_the_harness_argv(protocol):
    """判据 3：argv 里的 `--provider` 就是配置里的协议。"""
    provider = ProviderConfig.from_dict("p", {
        "protocol": protocol,
        "base_url": "https://example.invalid/v1",
        "model": "some-model",
    })
    argv, env, refusal = session_mod.provider_cli_detail(_Config(provider))
    assert refusal == "", f"{protocol}: 这一份设置应当可用，实际 refusal={refusal!r}"
    assert _argv_provider(argv) == protocol, argv
    # 顺带钉住它没有退化：其余参数仍在，key 走环境变量而不是命令行。
    assert "--model" in argv and "--base-url" in argv and "--api-key-env" in argv
    assert session_mod.PROVIDER_KEY_ENV in env


def test_the_default_provider_still_goes_out_as_openai():
    """反方向：没设协议的服务商，argv 仍是 openai——这一条守卫本批不许改动旧行为。"""
    provider = ProviderConfig("openai-main")
    argv, _env, _refusal = session_mod.provider_cli_detail(_Config(provider))
    assert _argv_provider(argv) == "openai", argv


def test_the_four_protocols_are_the_ones_the_harness_maps():
    """常量内容与顺序都要钉住：它是设置页下拉顺序，也是 Harness 认的四个值。"""
    assert HARNESS_PROTOCOLS == ("openai", "anthropic", "gemini", "responses")


# ---------------------------------------------------------------------------
# N06：生产进程要拿到**工作区身份**（`--workspace-id`）
# ---------------------------------------------------------------------------
#
# `memory.remember` 的缺省 scope 是 `workspace`，而 Harness 在 `HarnessConfig.workspace_id`
# 为空时直接回 `Refused{scope_not_owned}`。产品这一侧过去一个字节都不传，于是模型唯一还能写
# 的 session scope 又永不被注入 ⇒ "让助手记住这个项目"是一条死路。判据只有一条：argv 里那个
# 值必须与**执行文档里 `workspace.workspaceId`** 逐字相同（否则模型写进去的 scope id 与
# 记忆页读的 `runtime.describe.workspaceId` 就是两个工作区）。


def _reported_root(path):
    """`runtime.describe.workspaceRoot` 的拼写（也就是执行文档里的 `canonicalPath`）。

    Rust `pet_kernel::paths::display_path`：能 canonicalize 就 canonicalize，然后统一成
    **正斜杠**。实测（2026-11-16，`pet-harness serve --workspace C:\\…\\sub\\..\\workspace`
    → `runtime.describe.workspaceRoot`）返回 `C:/…/workspace`。
    """
    return session_mod._canonical_workspace_path(str(path))


def _document_workspace_id(root):
    """执行文档里 `workspace.workspaceId` 会是什么值（产品自己补写这一段的那条路）。

    走 `seed_required_fields`——`HarnessConfigLink.set_mode` / `AiSettingsClient.save`
    补写 `workspace` 那一段时用的就是它（`described` 就是服务端那次 `runtime.describe`），
    所以这就是"文档里的那个 id"，不是测试另算一份。
    """
    from pet.assistant import harness_config as config_mod

    patch = config_mod.seed_required_fields(
        {}, described={"workspaceRoot": _reported_root(root)})
    return str((patch.get("workspace") or {}).get("workspaceId") or "")


def _provider():
    return ProviderConfig.from_dict("p", {
        "base_url": "https://example.invalid/v1",
        "model": "some-model",
    })


def test_the_workspace_spelling_is_what_the_harness_reports(tmp_path):
    """派生身份的输入必须是服务端报的那一串字符（正斜杠、已解析），不是本机 `str(Path)`。

    拼错一个字符就是另一个 `ws:` id：模型写进去的那一格与记忆页读的
    `runtime.describe.workspaceId` 不是同一格，用户只会看到"它说记住了，列表里没有"。
    """
    (tmp_path / "sub").mkdir()
    (tmp_path / "workspace").mkdir()

    spelling = session_mod._canonical_workspace_path(str(tmp_path / "sub" / ".." / "workspace"))

    assert ".." not in spelling, spelling
    assert "\\" not in spelling, f"Rust 侧统一成正斜杠，反斜杠就是另一个 id：{spelling}"
    assert spelling == str((tmp_path / "workspace").resolve()).replace(os.sep, "/")


def test_the_workspace_id_in_argv_is_the_one_the_execution_document_carries(tmp_path):
    """argv 里的 `--workspace-id` == 执行文档里的 `workspace.workspaceId`（同一个字符串）。"""
    workspace = tmp_path / "project"
    workspace.mkdir()
    document_id = _document_workspace_id(workspace)
    assert document_id.startswith("ws:"), document_id

    argv, _env, refusal = session_mod.provider_cli_detail(
        _Config(_provider()), workspace=str(workspace))

    assert refusal == "", f"这一份设置应当可用，实际 refusal={refusal!r}"
    assert _argv_value(argv, session_mod.WORKSPACE_ID_FLAG) == document_id, argv


def test_two_workspaces_do_not_share_one_identity(tmp_path):
    """同一个目录每次都得到同一个 id，换目录就换 id——不是常量、也不是配置默认值。"""
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()

    ids = []
    for workspace in (first, second, first):
        argv, _env, _refusal = session_mod.provider_cli_detail(
            _Config(_provider()), workspace=str(workspace))
        ids.append(_argv_value(argv, session_mod.WORKSPACE_ID_FLAG))

    assert ids[0] and ids[1], ids
    assert ids[0] == ids[2], "同一个目录两次必须得到同一个身份"
    assert ids[0] != ids[1], "两个目录不许共用一个工作区身份"
    assert ids[0] == _document_workspace_id(first), "身份只认文档那一份派生"


def test_the_two_derivations_pin_the_same_literal():
    """Rust 与产品对同一串路径必须算出**同一个**字面量——"两个派生器合成一个"。

    Rust 侧同名的钉子：`crates/pet-harness/src/config_service.rs` 的
    `the_workspace_id_is_the_path_and_not_the_json_payload_of_it`，钉的是同一个字符串。
    两边各钉一次，任何一边改回别的算法（迁移导入以前哈希的是**路径的 JSON 编码**：带引号
    的那一串，于是同一个目录得到 `ws:a8b2310e175c4cc2` 而不是 `ws:b5316416a64931f0`），
    这一条就红。
    """
    from pet.assistant import harness_config as config_mod

    assert config_mod._derived_workspace_id("D:/projects/demo") == "ws:b5316416a64931f0"
    assert config_mod._derived_workspace_id("D:/projects/demo") != "ws:a8b2310e175c4cc2", (
        "路径的 JSON 编码不是路径：那个 id 属于同一目录的另一个工作区")
    # 空路径不发身份：一个所有机器共用的空工作区比没有身份更糟。
    assert config_mod._derived_workspace_id("") == ""


def test_every_spelling_of_one_directory_is_one_workspace(tmp_path):
    """一个目录只有**一个** id：正斜杠 / 反斜杠 / `..` / 尾随分隔符 / verbatim 前缀。

    W29 实测 `ws:c1d1…`（`D:/…`）与 `ws:e097…`（`D:\\…`）指的是同一个目录。两个 id 就是
    两个工作区：模型写进去的那一格与记忆页读的那一格不是同一格。
    """
    from pet.assistant import harness_config as config_mod

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "sub").mkdir()
    forward = str(workspace.resolve()).replace(os.sep, "/")
    spellings = [forward, f"{forward}/sub/..", f"{forward}/"]
    if os.name == "nt":
        # 一个 Windows 复制粘贴是反斜杠；`std::fs::canonicalize` 给的是 verbatim 形态。
        spellings += [forward.replace("/", "\\"), "\\\\?\\" + forward.replace("/", "\\")]

    ids = [config_mod._derived_workspace_id(spelling) for spelling in spellings]
    assert len(set(ids)) == 1, dict(zip(spellings, ids))
    assert ids[0].startswith("ws:") and len(ids[0]) == 19, ids[0]

    other = tmp_path / "other"
    other.mkdir()
    assert config_mod._derived_workspace_id(str(other)) != ids[0], (
        "不同目录必须不同身份：id 是路径的函数，不是常量")


def test_no_workspace_root_means_no_flag_at_all(tmp_path):
    """取不到工作区根就**不传**这个参数：宁可被拒，也不编一个 id。"""
    argv, _env, _refusal = session_mod.provider_cli_detail(_Config(_provider()), workspace="")

    assert _argv_value(argv, session_mod.WORKSPACE_ID_FLAG) is None, argv
    assert "--provider" in argv, "其余参数照旧"


def test_without_a_provider_the_argv_is_still_empty():
    """反方向：没有服务商时这一段一个字都不产出（接线之前的形状不许变）。"""

    class _NoProvider(_Config):
        def chat_settings(self):
            return _Settings(None)

    assert session_mod.provider_cli_detail(_NoProvider(None)) == ((), {}, "")


def test_the_assistant_puts_the_identity_of_its_own_workspace_in_the_argv(tmp_path):
    """接线这一端：`HarnessAssistant.args`（真正交给 `pet-harness serve` 的那一段）带身份，
    而且用的是这条连接**要用的**工作区（`--workspace` 那个目录），不是配置默认值。"""
    workspace = tmp_path / "launched"
    workspace.mkdir()

    assistant = session_mod.HarnessAssistant(
        _Config(_provider()), workspace=str(workspace), engine=session_mod.ENGINE_OFF)
    try:
        assert _argv_value(assistant.args, session_mod.WORKSPACE_ID_FLAG) == \
            _document_workspace_id(workspace), assistant.args
    finally:
        assistant.close()

