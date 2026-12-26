# -*- coding: utf-8 -*-
"""AUTO-MODEL Task A：输出上限**由 Harness 派生**，产品只声明它真知道的事实。

Task A 之前这里钉的是相反的口径：产品按"窗口 1/4、封顶 8192"自己补一个
``--max-output-tokens``，而且把 ``provider.max_tokens`` 的默认值 2048 当作"用户偏好"
一路传给 Harness——用户看不见，答案却被截在 2048。Task A 把两件事都收口：

1. **窗口是唯一必须给出的事实**（用户声明 / 端点 ``GET /models`` / 内置目录，都在保存文档
   时就跑过）。缺窗口 → 拒绝，理由只点名窗口，不再说"你只填了一半"，也不再要求补输出。
2. **输出上限不必填**：文档里有就带上，没有就**不带这个参数**，由
   ``pet_providers::limits::derived_output`` 派生并记 ``outputDerived``。产品不再自己算一遍
   ——同一规则只能有一处实现。
3. **隐形 2048 消失**：只有 ``max_tokens_explicit``（用户真的设过）才算偏好；出厂默认值
   不再被当作 ``--max-tokens`` 传下去。旧引擎的默认行为不变（它自己的 ``max_tokens``
   照旧生效，那是另一条链路）。

每条都从**真的交给 Harness 的 argv** 与 ``model_limits`` 事实里读，不读中间变量。
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
from contextlib import closing

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from pet.assistant import harness_session as session_mod
from pet.token_scale import compact_tokens


class _Provider:
    """一份**不读真实配置**的服务商替身（凭据是假的，绝不发请求）。"""

    base_url = "https://example.invalid/v1"
    model = "fake-model"
    api_key = "sk-test-only-not-a-real-key"
    api_key_ref = ""

    def __init__(
        self,
        *,
        context_window=None,
        max_output_tokens=None,
        max_tokens=2048,
        max_tokens_explicit=False,
    ):
        self.context_window = context_window
        self.max_output_tokens = max_output_tokens
        self.max_tokens = max_tokens
        self.max_tokens_explicit = max_tokens_explicit


class _Config:
    """`provider_cli_detail` 只用到这两个入口（外加标识服务商目录用的 `get`）。"""

    dir = ""

    def __init__(self, provider):
        self._provider = provider

    def chat_settings(self):
        provider = self._provider

        class _Settings:
            active_config = provider

        return _Settings()

    def resolve_api_key(self, provider):
        return "test-key"

    def get(self, key, default=None):
        return default


def _flag_value(args, flag):
    """argv 里某个 flag 的值（没有就返回 ``None``）。"""
    tokens = [str(item) for item in args]
    for index, token in enumerate(tokens):
        if token == flag:
            return tokens[index + 1] if index + 1 < len(tokens) else ""
    return None


def _write_connections(root, models):
    document = {
        "assistantModelRef": {"connectionId": "conn:test", "modelId": "model-b"},
        "connections": [{
            "connectionId": "conn:test", "baseUrl": "https://catalog.example.invalid/v1",
            "protocol": "openai_chat", "authMode": "none", "models": models,
        }],
    }
    with closing(sqlite3.connect(root / "harness.sqlite3")) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS config_documents "
                           "(namespace TEXT PRIMARY KEY, document TEXT)")
        connection.execute("INSERT OR REPLACE INTO config_documents VALUES (?, ?)",
                           ("harness.connections", json.dumps(document)))


def test_catalog_model_and_limits_reach_argv_and_ui_together(tmp_path):
    provider = _Provider(context_window=32_768, max_output_tokens=4_096)
    provider.model = "model-a"
    config = _Config(provider)
    _write_connections(tmp_path, [{"id": "model-b", "facts": {
        "contextWindow": {"state": "supported", "value": 65_536},
        "maxOutputTokens": 8_192,
    }}])
    args, _env, refusal = session_mod.provider_cli_detail(config, root=tmp_path)

    assert refusal == ""
    assert _flag_value(args, "--model") == "model-b"
    assert _flag_value(args, "--context-window") == "65536"
    assert _flag_value(args, "--max-output-tokens") == "8192"

    assistant = session_mod.HarnessAssistant(config, root=tmp_path, workspace=tmp_path,
                                             engine=session_mod.ENGINE_STDIO)
    try:
        assert assistant.model_limits["effectiveOutput"] == 8_192
        _write_connections(tmp_path, [{"id": "model-b", "facts": {"contextWindow": 131_072}}])
        assert assistant.apply_capability_policy() is True
        assert _flag_value(assistant.args, "--model") == "model-b"
        assert _flag_value(assistant.args, "--context-window") == "131072"
        assert _flag_value(assistant.args, "--max-output-tokens") is None
        assert assistant.model_limits["contextWindow"] == 131_072
        assert assistant.model_limits["effectiveOutput"] is None
    finally:
        assistant.close()


@pytest.mark.parametrize("identity_overrides", [
    {"model": "model-a"},
])
def test_catalog_without_selected_model_facts_ignores_mismatched_legacy_limits(
    tmp_path, identity_overrides,
):
    """目录选中的模型没有 facts、而旧聊天配置指向**另一个模型**时，不拿它的窗口。"""
    provider = _Provider(context_window=32_768, max_output_tokens=4_096)
    provider.model = "model-b"
    provider.base_url = "https://catalog.example.invalid/v1"
    provider.api_key = ""
    for field, value in identity_overrides.items():
        setattr(provider, field, value)
    _write_connections(tmp_path, [{"id": "model-b"},
                                  {"id": "model-a", "facts": {"contextWindow": 65_536}}])
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider), root=tmp_path)

    assert refusal == ""
    assert _flag_value(args, "--model") == "model-b"
    assert _flag_value(args, "--context-window") is None
    assert _flag_value(args, "--max-output-tokens") is None


@pytest.mark.parametrize("identity_overrides", [
    {"base_url": "https://other.example.invalid/v1"},
    {"protocol": "anthropic"},
    {"api_key_ref": "provider/other"},
])
def test_catalog_without_selected_model_facts_still_uses_the_same_models_legacy_limits(
    tmp_path, identity_overrides,
):
    """同一模型换了连接（端点/协议/凭据引用不同）仍采用那份窗口。

    窗口是**模型事实**，与连哪条线无关；只有"模型不是同一个"才叫串模型。若把端点/协议
    也当门槛，正常的"目录与旧聊天配置走不同连接、但指向同一模型"会丢掉窗口，交给 Harness
    现场 `GET /models`——假端点与本地端点没有这一步，会直接拒绝启动。
    """
    provider = _Provider(context_window=32_768, max_output_tokens=4_096)
    provider.model = "model-b"
    provider.base_url = "https://catalog.example.invalid/v1"
    provider.api_key = ""
    for field, value in identity_overrides.items():
        setattr(provider, field, value)
    _write_connections(tmp_path, [{"id": "model-b"},
                                  {"id": "model-a", "facts": {"contextWindow": 65_536}}])
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider), root=tmp_path)

    assert refusal == ""
    assert _flag_value(args, "--model") == "model-b"
    assert _flag_value(args, "--context-window") == "32768"
    assert _flag_value(args, "--max-output-tokens") == "4096"


def test_catalog_without_selected_model_facts_uses_matching_legacy_limits(tmp_path):
    provider = _Provider(context_window=32_768, max_output_tokens=4_096)
    provider.model = "model-b"
    provider.base_url = "https://catalog.example.invalid/v1"
    provider.api_key = ""
    _write_connections(tmp_path, [{"id": "model-b"}])
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider), root=tmp_path)

    assert refusal == ""
    assert _flag_value(args, "--model") == "model-b"
    assert _flag_value(args, "--context-window") == "32768"
    assert _flag_value(args, "--max-output-tokens") == "4096"


# ------------------------------------------- ① 只声明窗口：能起，且不替用户编输出值
def test_only_the_window_is_declared_and_the_ceiling_is_left_to_the_harness():
    """只声明窗口 → 能提交；``--max-output-tokens`` **不出现**，由 Harness 派生。"""
    provider = _Provider(context_window=65536, max_output_tokens=None)
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == "", f"只声明窗口不该拒绝这一轮：{refusal!r}"
    assert _flag_value(args, "--context-window") == "65536"
    assert _flag_value(args, "--max-output-tokens") is None, (
        "产品不再自己补一个输出上限：派生只有 Harness 那一处"
    )

    facts = session_mod.model_limit_facts(provider)
    assert facts["outputDerived"] is True, "派生的上限必须标成派生的"
    assert facts["effectiveOutput"] is None, "产品没有选过任何输出值"
    assert facts["maxOutputTokens"] is None, "用户没声明的模型事实不该被就地改写"
    note = " ".join(facts["notes"])
    assert "派生" in note, facts["notes"]


@pytest.mark.parametrize("raw_output", [None, 0, "", "abc", -4096])
def test_a_half_declaration_that_is_not_a_number_is_treated_as_not_declared(raw_output):
    """`max_output_tokens` 写成 0/垃圾值 = 没声明 → 同样交给 Harness 派生。"""
    provider = _Provider(context_window=32768, max_output_tokens=raw_output)
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == ""
    assert _flag_value(args, "--context-window") == "32768"
    assert _flag_value(args, "--max-output-tokens") is None


def test_a_declared_ceiling_is_passed_through_unchanged():
    """文档里真的声明了输出上限 → 原样传给 Harness，并标成不是派生的。"""
    provider = _Provider(context_window=131_072, max_output_tokens=8_192)
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == ""
    assert _flag_value(args, "--max-output-tokens") == "8192"
    facts = session_mod.model_limit_facts(provider)
    assert facts["outputDerived"] is False
    assert facts["effectiveOutput"] == 8192
    assert facts["notes"] == (), "声明的模型事实不需要解释"


# ------------------------------------- ② 缺窗口：交给 Harness 现场要，产品不拒也不猜
def test_a_declared_ceiling_without_a_window_is_passed_and_explained():
    """声明了上限、窗口还没到 → 上限照样传（窗口可由接口给），并留一句可读的解释。

    Task A 删掉的两句话在这里各有一条断言：不再说"只声明了一半"（现在根本不算半份），
    也不再让用户去填"真实的数字"（输出上限不需要人填）。
    """
    provider = _Provider(context_window=None, max_output_tokens=8192)
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == "", f"缺窗口不是产品侧的拒绝点：{refusal!r}"
    assert _flag_value(args, "--context-window") is None, "产品绝不编一个窗口出来"
    # 文档里声明过的输出上限照样传：窗口可以由接口给出，那时这条声明就有用。
    assert _flag_value(args, "--max-output-tokens") == "8192"
    facts = session_mod.model_limit_facts(provider)
    assert facts["contextWindow"] is None
    note = " ".join(facts["notes"])
    assert "GET /models" in note, facts["notes"]
    assert "不替你猜" in note, facts["notes"]
    for gone in ("只声明了一半", "填上真实的数字"):
        assert gone not in note, note


def test_a_model_capability_that_contradicts_itself_is_still_refused():
    """反向守卫：模型的最大输出大于窗口仍是**事实写错**，不是能裁的偏好。"""
    args, _env, refusal = session_mod.provider_cli_detail(
        _Config(_Provider(context_window=8192, max_output_tokens=16384))
    )

    assert refusal
    # Astra P1-3：普通设置已经没有「最大输出」输入框，所以这句话**不许**再指点用户去改
    # 那个不存在的控件；要点名是哪一份来源的事实冲突 + 用户真做得到的动作。
    # 2026-11-23 复审 P1：这句话会上屏，所以两个数走紧凑尺（`16k` / `8.2k`）；
    # 冲突本身仍按**精确事实**判（这个用例的 provider 就是 16384 vs 8192）。
    assert "16k" in refusal and "8.2k" in refusal, refusal
    assert "16384" not in refusal and "8192" not in refusal, refusal
    assert "刷新" in refusal or "重新识别" in refusal, refusal
    assert "请改小" not in refusal and "最大输出" not in refusal.replace("输出上限", ""), refusal
    assert _flag_value(args, "--max-output-tokens") is None


# --------------------------------- ③ 隐形 2048：默认值不是用户偏好
def test_the_default_answer_length_is_not_sent_as_a_preference():
    """`ProviderConfig` 的出厂 `max_tokens=2048` 不再变成 `--max-tokens`（Task A 的隐形上限）。"""
    provider = _Provider(context_window=131_072, max_output_tokens=None, max_tokens=2048)
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == ""
    assert _flag_value(args, "--max-tokens") is None, (
        "没人设过的 2048 不许被当成用户偏好截断答案"
    )
    facts = session_mod.model_limit_facts(provider)
    assert facts["effectiveMaxTokens"] is None
    assert facts["preferenceClippedFrom"] is None


# ------------------------------------------------------------ ④ 显式偏好照旧生效
@pytest.mark.parametrize(
    "provider, clipped",
    [
        (_Provider(context_window=8192, max_output_tokens=4096,
                   max_tokens=100_000, max_tokens_explicit=True), 4096),
        (_Provider(context_window=8192, max_output_tokens=None,
                   max_tokens=100_000, max_tokens_explicit=True), 8192),
        (_Provider(context_window=16384, max_output_tokens=8192,
                   max_tokens=100_000, max_tokens_explicit=True), 8192),
    ],
)
def test_an_explicit_preference_larger_than_the_usable_output_is_clipped_not_refused(
    provider, clipped
):
    """用户真的设过的偏好超额度 → 不拒整轮；argv 里是裁小后的值，"由 X 调为 Y" 可读。"""
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == "", f"偏好超额度不该拒这一轮：{refusal!r}"
    assert _flag_value(args, "--max-tokens") == str(clipped)

    facts = session_mod.model_limit_facts(provider)
    assert facts["effectiveMaxTokens"] == clipped
    assert facts["preferenceClippedFrom"] == 100_000
    # 事实（上面两行）仍是精确整数；给用户看的那句 notes 走紧凑尺
    note = " ".join(facts["notes"])
    assert compact_tokens(100_000) in note and compact_tokens(clipped) in note, note
    assert "100000" not in note, note
    assert "调为" in note, note


def test_an_explicit_preference_that_fits_is_passed_through_without_a_note():
    """偏好装得下时原样交过去，也不制造一条"调过"的假记录。"""
    provider = _Provider(
        context_window=65_536, max_output_tokens=8_192,
        max_tokens=2048, max_tokens_explicit=True,
    )
    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider))

    assert refusal == ""
    assert _flag_value(args, "--max-tokens") == "2048"
    facts = session_mod.model_limit_facts(provider)
    assert facts["effectiveMaxTokens"] == 2048
    assert facts["preferenceClippedFrom"] is None
    assert facts["notes"] == ()


# --------------------------------------------------------------- ⑤ effectiveOutput 事实
@pytest.mark.parametrize(
    "provider, expected",
    [
        # 用户声明的模型事实：原样采用。
        (_Provider(context_window=65_536, max_output_tokens=8_192), 8_192),
        # 只有窗口：产品不选值，交给 Harness 派生。
        (_Provider(context_window=32_768, max_output_tokens=None), None),
        # 两个都没声明：同样不传（连窗口也没有 → 上面那条拒绝路径）。
        (_Provider(context_window=None, max_output_tokens=None), None),
    ],
)
def test_effective_output_is_the_value_that_really_goes_to_the_harness(provider, expected):
    """`effectiveOutput` 就是 argv 里那个 `--max-output-tokens`（产品没选就为 ``None``）。"""
    args, _env, _refusal = session_mod.provider_cli_detail(_Config(provider))
    facts = session_mod.model_limit_facts(provider)

    sent = _flag_value(args, "--max-output-tokens")
    assert facts["effectiveOutput"] == expected
    assert sent == (None if expected is None else str(expected)), (sent, expected)


def test_the_assistant_exposes_the_facts_for_the_ui():
    """`HarnessAssistant.model_limits` 与真正起进程用的 argv 是同一件事（界面读这一格）。"""
    provider = _Provider(
        context_window=65_536, max_output_tokens=None,
        max_tokens=100_000, max_tokens_explicit=True,
    )
    assistant = session_mod.HarnessAssistant(_Config(provider), engine=session_mod.ENGINE_STDIO)
    try:
        facts = assistant.model_limits
        assert facts["outputDerived"] is True
        assert facts["effectiveOutput"] is None
        assert _flag_value(assistant.args, "--max-output-tokens") is None
        # 显式偏好仍然被裁到窗口，且有可读记录。
        assert _flag_value(assistant.args, "--max-tokens") == "65536"
        assert facts["notes"], "把 100000 裁到窗口必须留下一条可读记录"
        assert assistant.submit_refusal() == ""
    finally:
        assistant.close()


def test_a_real_provider_config_only_sends_a_preference_the_user_set():
    """真的 `ProviderConfig`：没设过 `max_tokens` → 不传；设过 → 原样传（旧引擎不受影响）。"""
    from pet.chat.models import ProviderConfig

    untouched = ProviderConfig.from_dict(
        "openai-main",
        {"model": "fake-model", "context_window": 65_536, "max_output_tokens": 8_192},
    )
    assert untouched.max_tokens == 2048, "旧引擎的出厂值照旧"
    assert untouched.max_tokens_explicit is False
    args, _env, refusal = session_mod.provider_cli_detail(_Config(untouched))
    assert refusal == ""
    assert _flag_value(args, "--max-tokens") is None, (
        "没人设过的 2048 不许变成 Harness 的输出上限"
    )

    chosen = ProviderConfig.from_dict(
        "openai-main",
        {
            "model": "fake-model",
            "context_window": 65_536,
            "max_output_tokens": 8_192,
            "max_tokens": 4096,
        },
    )
    assert chosen.max_tokens_explicit is True
    args, _env, refusal = session_mod.provider_cli_detail(_Config(chosen))
    assert refusal == ""
    assert _flag_value(args, "--max-tokens") == "4096", "用户设过的偏好照旧生效"


def test_the_old_engine_default_is_unchanged():
    """旧引擎不动：`ProviderConfig.max_tokens` 仍是 2048，且仍会发进它自己的请求体。"""
    from pet.chat.models import ProviderConfig

    absent = ProviderConfig.from_dict("openai-main", {"model": "fake-model"})
    assert absent.max_tokens == 2048
    # 落盘形状不变：`max_tokens_explicit` 不进配置文件，`max_tokens` 该在还在。
    written = absent.to_dict()
    assert "max_tokens_explicit" not in written
    assert written.get("max_tokens", 2048) == 2048
    # 旧引擎的请求体直接读 `config.max_tokens`（`pet/chat/providers.py`），这一格没被动过。
    source = io.open("pet/chat/providers.py", encoding="utf-8").read()
    assert "'max_tokens':config.max_tokens" in source.replace(" ", ""), (
        "旧引擎的请求体必须仍然用 provider.max_tokens"
    )


def test_a_default_written_to_disk_does_not_come_back_as_a_user_preference():
    """出厂 2048 落盘再读回仍是**默认值**，不是用户偏好。

    真实 DS goal R2 证据（``scratch-recover/kimi-live-ds-goal-fixed/repeat-2``）：启动 argv
    里同时有 ``--max-output-tokens 8192`` 和 ``--max-tokens 2048``，而那次运行没有任何人设过
    输出偏好；第 5 个响应因此在 ``completion_tokens=2048`` 处 ``finish_reason=length``。
    来源是 ``to_dict()`` 把 dataclass 出厂值写进配置文件、``from_dict()`` 又把"键在"当成
    "用户设过"——保存一次就长出隐形上限。
    """
    from pet.chat.models import ChatSettings, ProviderConfig

    settings = ChatSettings(
        active_provider="panel-c4",
        providers={"panel-c4": ProviderConfig(
            "panel-c4", name="panel-c4", model="deepseek-flash",
            context_window=1_048_576, max_output_tokens=8_192)},
    )
    stored = settings.to_dict()
    # 盘上形状不变：旧引擎照旧读这一格，所以出厂值该在还在。
    assert stored["providers"]["panel-c4"]["max_tokens"] == 2048

    reloaded = ChatSettings.from_dict(stored).active_config
    assert reloaded.max_tokens == 2048, "旧引擎的出厂值照旧"
    assert reloaded.max_tokens_explicit is False, (
        "产品自己写下去的出厂 2048 不是用户偏好"
    )
    args, _env, refusal = session_mod.provider_cli_detail(_Config(reloaded))
    assert refusal == ""
    assert _flag_value(args, "--max-tokens") is None, (
        "保存一次就长出 --max-tokens=2048，正是被修掉的隐形上限"
    )
    assert _flag_value(args, "--max-output-tokens") == "8192"


def test_a_saved_non_default_limit_is_still_a_user_preference():
    """盘上那个数与出厂值不同 = 用户真的设过，照旧交给 Harness（不许把显式上限一起丢掉）。"""
    from pet.chat.models import ChatSettings, ProviderConfig

    settings = ChatSettings(
        active_provider="panel-c4",
        providers={"panel-c4": ProviderConfig(
            "panel-c4", name="panel-c4", model="deepseek-flash",
            context_window=1_048_576, max_output_tokens=8_192,
            max_tokens=4_096)},
    )
    reloaded = ChatSettings.from_dict(settings.to_dict()).active_config

    assert reloaded.max_tokens_explicit is True
    args, _env, refusal = session_mod.provider_cli_detail(_Config(reloaded))
    assert refusal == ""
    assert _flag_value(args, "--max-tokens") == "4096"


def test_the_derivation_is_not_duplicated_on_the_product_side():
    """派生只有 Harness 一处：产品侧不再有 `filled_output_cap` / 那两个常量。"""
    for gone in ("filled_output_cap", "OUTPUT_FILL_DIVISOR", "OUTPUT_FILL_CEILING"):
        assert not hasattr(session_mod, gone), (
            f"{gone} 还在产品侧：派生规则必须只有一处（pet_providers::limits）"
        )
