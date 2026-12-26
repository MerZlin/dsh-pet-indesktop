# -*- coding: utf-8 -*-
"""启动模型事实的统一解析：用户/连接事实优先，精确 (provider, model) 目录兜底。

用户反例（P0-1 / P0-2 / P1-5）：

* 目录里的 GPT 模型没有落盘窗口时，启动仍应带到目录窗口/输出，而不是等设置页保存；
* 自定义网关的裸模型 id 不跨 provider 继承官方目录；只有已确认 DeepSeek 型号保留适配器档位；
* 旧 `chat_inline` 视觉回退 + 档位（facts 或目录补的）要并进同一份 `--capabilities`；
* `facts` 只有 `reasoningEfforts` 时，老 `provider.context_window/max_output_tokens` 继续生效；
* 用户显式 `unknown` / `unsupported` 覆盖目录与旧回退，不能被改写成 false；
* 镜像（`mirror_provider`）、启动 argv（`provider_cli_detail`）、附件判断三条链读同一份解析。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import ai_settings_entry  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import model_caps  # noqa: E402
from pet.config import Config  # noqa: E402

GPT_MODEL = "gpt-5.2"
GPT_WINDOW = 400_000
GPT_OUTPUT = 128_000
GPT_EFFORTS = ["none", "low", "medium", "high", "xhigh"]
CUSTOM_BASE = "https://gw.example.invalid/v1"


class _Provider:
    """一份不读真实配置、不发请求的服务商替身。"""

    def __init__(
        self,
        *,
        model=GPT_MODEL,
        base_url="https://api.openai.com/v1",
        protocol="openai",
        vision_same_as_chat=True,
        context_window=None,
        max_output_tokens=None,
        api_key="",
        thinking="auto",
        reasoning_effort="high",
    ):
        self.model = model
        self.base_url = base_url
        self.protocol = protocol
        self.api_key = api_key
        self.thinking = thinking
        self.reasoning_effort = reasoning_effort
        self.api_key_ref = ""
        self.vision_same_as_chat = vision_same_as_chat
        self.vision_model = ""
        self.vision_base_url = ""
        self.vision_api_key = ""
        self.vision_api_key_ref = ""
        self.context_window = context_window
        self.max_output_tokens = max_output_tokens
        self.max_tokens = 2048
        self.max_tokens_explicit = False


class _Config:
    def __init__(self, provider, *, directory="", values=None):
        self._provider = provider
        self.dir = directory
        self.values = dict(values or {})
        self.save_calls = 0

    def chat_settings(self):
        provider = self._provider

        class _Settings:
            active_config = provider

        return _Settings()

    def resolve_api_key(self, provider):
        return "test-key"

    def get(self, key, default=None):
        return self.values.get(key, default)

    def save(self):
        self.save_calls += 1
        return True


def _flag(args, flag):
    tokens = [str(item) for item in args]
    if flag not in tokens:
        return None
    index = tokens.index(flag)
    return tokens[index + 1] if index + 1 < len(tokens) else ""


def _capabilities(args):
    value = _flag(args, session_mod.CAPABILITIES_FLAG)
    return json.loads(value) if value else None


def _write_connections(root, *, model=GPT_MODEL, base_url="https://api.openai.com/v1",
                       protocol="openai_chat", facts=None):
    document = {
        "connections": [{
            "connectionId": "conn:test",
            "protocol": protocol,
            "baseUrl": base_url,
            "models": [{"id": model, "facts": dict(facts or {})}],
        }],
        "assistantModelRef": {
            "connectionId": "conn:test", "modelId": model, "protocol": protocol,
        },
    }
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "harness.sqlite3")) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS config_documents "
            "(namespace TEXT PRIMARY KEY, document TEXT)")
        connection.execute(
            "INSERT OR REPLACE INTO config_documents VALUES (?, ?)",
            ("harness.connections", json.dumps(document)))
    return document


def _mirror_document(model_id=GPT_MODEL, *, base_url="https://api.openai.com/v1",
                     protocol="openai_chat", facts=None):
    return {
        "connections": [{
            "connectionId": "conn:test",
            "protocol": protocol,
            "baseUrl": base_url,
            "credentialRef": "",
            "models": [{"id": model_id, "facts": dict(facts or {})}],
        }],
        "assistantModelRef": {
            "connectionId": "conn:test", "modelId": model_id, "protocol": protocol,
        },
    }


# ------------------------------------------------ 1. 目录 GPT 缺落盘窗口仍可启动
def test_catalog_gpt_without_saved_window_still_starts(tmp_path):
    """老配置/未保存 facts 的官方 GPT：启动必须带目录窗口与输出，不必等设置页保存。"""
    root = tmp_path / "saved"
    _write_connections(root, facts={})
    provider = _Provider()          # api.openai.com/v1 + gpt-5.2，窗口/输出都未声明

    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider), root=root)

    assert refusal == "", refusal
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) == str(GPT_WINDOW)
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == str(GPT_OUTPUT)
    payload = _capabilities(args)
    assert payload["imageInput"] is True
    assert payload["toolCalling"] is True
    assert payload["thinking"] is True
    assert payload["reasoningEfforts"] == GPT_EFFORTS


def test_catalog_gpt_without_any_connection_document_still_starts(tmp_path):
    """连连接文档都还没有的旧配置：按配置自身的 (base_url, model) 精确命中目录。"""
    provider = _Provider()
    args, _env, refusal = session_mod.provider_cli_detail(
        _Config(provider, directory=str(tmp_path / "empty")))
    assert refusal == ""
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) == str(GPT_WINDOW)
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == str(GPT_OUTPUT)
    assert _capabilities(args)["reasoningEfforts"] == GPT_EFFORTS


# ------------------------------------------------ 2. 自定义网关不继承官方目录
def test_custom_gateway_does_not_inherit_official_catalog(tmp_path):
    """同一个裸 id `gpt-5.2` 挂在自定义网关上：窗口/输出/能力/档位都不套官方目录。"""
    root = tmp_path / "saved"
    _write_connections(root, model=GPT_MODEL, base_url=CUSTOM_BASE, facts={})
    provider = _Provider(base_url=CUSTOM_BASE, vision_same_as_chat=False)

    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider), root=root)

    assert refusal == ""
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) is None
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) is None
    assert _capabilities(args) is None
    assert session_mod.capability_args(
        provider, {"thinking": {"state": "supported"}}
    ) == (session_mod.CAPABILITIES_FLAG, json.dumps({"thinking": True}))
    assert session_mod.reasoning_effort_arg(
        _Config(provider), {"thinking": {"state": "supported"}}, GPT_MODEL
    ) == ()


def test_custom_gateway_keeps_only_confirmed_deepseek_adapter_defaults():
    """中转站的三个 DeepSeek 精确 id 有适配器档位；其它官方事实仍不跨 provider。"""
    provider = _Provider(
        model="deepseek-v4.1-flash", base_url=CUSTOM_BASE, vision_same_as_chat=False)
    resolved = session_mod.resolve_launch_facts(
        None, model=provider.model, base_url=provider.base_url)
    assert resolved["thinking"] == {"state": "supported", "source": "catalog"}
    assert resolved["reasoningEfforts"] == {
        "value": ["low", "high", "max"], "source": "catalog"}
    assert "contextWindow" not in resolved and "maxOutputTokens" not in resolved
    assert "imageInput" not in resolved and "toolCalling" not in resolved
    assert session_mod.reasoning_effort_arg(_Config(provider), {}, provider.model) == ()
    explicit = _Config(provider, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "high"})
    assert session_mod.reasoning_effort_arg(explicit, {}, provider.model) == (
        session_mod.REASONING_EFFORT_FLAG, "high")


# ------------------------------------------------ 3. 旧 chat_inline + 档位不丢 imageInput
def test_legacy_chat_inline_image_true_merges_with_efforts_in_one_capabilities():
    """无显式 imageInput 的旧配置：视觉路由的 true 与档位进同一份 JSON。"""
    provider = _Provider(base_url=CUSTOM_BASE, vision_same_as_chat=True)
    facts = {"reasoningEfforts": ["low", "high"]}

    args = session_mod.capability_args(provider, facts)

    assert list(args).count(session_mod.CAPABILITIES_FLAG) == 1
    payload = _capabilities(args)
    assert payload == {"imageInput": True, "reasoningEfforts": ["low", "high"]}
    assert session_mod.image_input_declared(provider, facts) is True


def test_catalog_efforts_without_image_fact_keep_legacy_image_true():
    """目录补出档位（无 imageInput 键）时，旧视觉回退仍要合并进同一份 --capabilities。"""
    model = "deepseek-v4.1-flash-1017"
    provider = _Provider(
        model=model, base_url="https://api.deepseek.com/v1", vision_same_as_chat=True)
    assert session_mod.resolve_launch_facts(
        None, model=model, base_url=provider.base_url
    )["reasoningEfforts"]["value"] == ["low", "high", "max"]

    payload = _capabilities(session_mod.capability_args(provider, {}))

    assert payload["imageInput"] is True
    assert payload["reasoningEfforts"] == ["low", "high", "max"]
    assert session_mod.image_input_declared(provider, {}) is True


# ------------------------------------------------ 4. facts 只有档位仍保留老窗口/输出
def test_efforts_only_facts_keep_legacy_provider_window_and_output(tmp_path):
    root = tmp_path / "saved"
    _write_connections(root, model="model-legacy", base_url="https://example.invalid/v1",
                       facts={"reasoningEfforts": ["low", "high"]})
    provider = _Provider(
        model="model-legacy", base_url="https://example.invalid/v1",
        vision_same_as_chat=False, context_window=64_000, max_output_tokens=8_192)

    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider), root=root)

    assert refusal == ""
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) == "64000"
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == "8192"
    assert _capabilities(args) == {"reasoningEfforts": ["low", "high"]}

    # 直接调纯函数同样保留（文档里只有档位不能把旧字段当成“已声明”）。
    direct_args, direct_refusal, limits = session_mod._model_limits(
        provider, {"reasoningEfforts": ["low", "high"]})
    assert direct_refusal == ""
    assert _flag(direct_args, session_mod.CONTEXT_WINDOW_FLAG) == "64000"
    assert _flag(direct_args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == "8192"
    assert limits["contextWindow"] == 64_000 and limits["maxOutputTokens"] == 8_192


def test_saved_provider_limits_outrank_catalog_defaults(tmp_path):
    root = tmp_path / "saved"
    _write_connections(root, facts={"reasoningEfforts": ["low", "high"]})
    provider = _Provider(context_window=64_000, max_output_tokens=8_192)

    args, _env, refusal = session_mod.provider_cli_detail(_Config(provider), root=root)

    assert refusal == ""
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) == "64000"
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == "8192"
    assert _capabilities(args)["reasoningEfforts"] == ["low", "high"]


def test_legacy_vision_route_outranks_catalog_but_explicit_key_wins():
    provider = _Provider(vision_same_as_chat=False)
    provider.vision_model = "qwen-vl-max"
    provider.vision_base_url = "https://dashscope.aliyuncs.com/v1"
    provider.vision_api_key = "sk-vision"
    payload = _capabilities(session_mod.capability_args(provider, {}))
    assert payload["imageInput"] is False
    explicit = _capabilities(session_mod.capability_args(
        provider, {"imageInput": {"state": "supported", "source": "user"}}))
    assert explicit["imageInput"] is True


# ------------------------------------------------ 5. 用户显式 unknown / unsupported 保持
def test_user_explicit_unknown_overrides_legacy_fallback_and_catalog():
    provider = _Provider(base_url=CUSTOM_BASE, vision_same_as_chat=True)
    facts = {
        "imageInput": {"state": "unknown", "source": "user"},
        "reasoningEfforts": ["low", "high"],
    }
    payload = _capabilities(session_mod.capability_args(provider, facts))
    assert payload == {"reasoningEfforts": ["low", "high"]}
    assert session_mod.image_input_declared(provider, facts) is None


def test_explicit_unknown_on_catalog_model_stays_unknown():
    user_facts = {"imageInput": {"state": "unknown", "source": "user"}}
    provider = _Provider()          # openai/gpt-5.2 有目录 imageInput=true
    resolved = session_mod.resolve_launch_facts(
        user_facts, model=GPT_MODEL, base_url=provider.base_url)
    assert model_caps.state_of(resolved, model_caps.IMAGE_KEY) is None

    payload = _capabilities(session_mod.capability_args(provider, user_facts))
    assert "imageInput" not in payload
    assert payload["toolCalling"] is True
    assert payload["reasoningEfforts"] == GPT_EFFORTS
    assert session_mod.image_input_declared(provider, user_facts) is None


def test_explicit_unsupported_overrides_legacy_fallback_and_catalog():
    provider = _Provider(vision_same_as_chat=True)
    facts = {
        "imageInput": {"state": "unsupported", "source": "user"},
        "reasoningEfforts": ["low", "high"],
    }
    payload = _capabilities(session_mod.capability_args(provider, facts))
    assert payload == {
        "imageInput": False, "toolCalling": True, "thinking": True,
        "reasoningEfforts": ["low", "high"],
    }
    assert session_mod.image_input_declared(provider, facts) is False

    catalog_override = session_mod.resolve_launch_facts(
        {"imageInput": {"state": "unsupported", "source": "user-config"}},
        model=GPT_MODEL, base_url=provider.base_url)
    assert model_caps.state_of(catalog_override, model_caps.IMAGE_KEY) is False
    assert session_mod.image_input_declared(
        provider, {"imageInput": {"state": "unsupported", "source": "user-config"}}
    ) is False


# ------------------------------------------------ 6. 镜像 / 启动 argv / 协议一致
def test_mirror_provider_and_startup_argv_share_catalog_defaults(tmp_path):
    config = Config(base=tmp_path / "cfg")
    document = _mirror_document(GPT_MODEL, facts={})
    ai_settings_entry.mirror_provider(config, document)

    provider = config.chat_settings().active_config
    assert provider.model == GPT_MODEL
    assert provider.base_url == "https://api.openai.com/v1"
    assert provider.protocol == "openai"
    assert (provider.context_window, provider.max_output_tokens) == (GPT_WINDOW, GPT_OUTPUT)

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    args, _env, refusal = session_mod.provider_cli_detail(
        _Config(provider, directory=str(tmp_path / "cfg")), root=empty_root)
    assert refusal == ""
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) == str(GPT_WINDOW)
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == str(GPT_OUTPUT)
    assert _flag(args, "--provider") == "openai"
    assert _capabilities(args)["reasoningEfforts"] == GPT_EFFORTS

    # 同一份文档落进连接库时，启动协议仍是文档里的线协议，镜像保存的是对应短名。
    saved_root = tmp_path / "saved"
    _write_connections(saved_root, facts={})
    wire = document["connections"][0]["protocol"]
    assert ai_settings_entry.WIRE_PROVIDER_PROTOCOL[wire] == provider.protocol
    saved_args, _saved_env, saved_refusal = session_mod.provider_cli_detail(
        _Config(provider, directory=str(tmp_path / "cfg")), root=saved_root)
    assert saved_refusal == ""
    assert _flag(saved_args, "--provider") == wire
    assert _flag(saved_args, "--model") == GPT_MODEL
    assert _flag(saved_args, session_mod.CONTEXT_WINDOW_FLAG) == str(GPT_WINDOW)
    assert _flag(saved_args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == str(GPT_OUTPUT)


def test_mirror_provider_does_not_inherit_catalog_for_custom_gateway(tmp_path):
    config = Config(base=tmp_path / "cfg")
    ai_settings_entry.mirror_provider(config, _mirror_document(
        GPT_MODEL, base_url=CUSTOM_BASE, facts={}))
    provider = config.chat_settings().active_config
    assert provider.model == GPT_MODEL
    assert provider.context_window is None
    assert provider.max_output_tokens is None

    root = tmp_path / "saved"
    _write_connections(root, model=GPT_MODEL, base_url=CUSTOM_BASE, facts={})
    args, _env, refusal = session_mod.provider_cli_detail(
        _Config(provider, directory=str(tmp_path / "cfg")), root=root)
    assert refusal == ""
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) is None
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) is None


def test_attachment_gate_uses_the_same_resolved_facts(tmp_path):
    from pet.assistant import harness_attachments

    config = Config(base=tmp_path / "cfg")
    root = session_mod.harness_root(config)
    _write_connections(root, model=GPT_MODEL, base_url="https://api.openai.com/v1", facts={})
    provider = config.chat_settings().active_config
    provider.model = GPT_MODEL
    provider.base_url = "https://api.openai.com/v1"
    provider.vision_same_as_chat = True

    gate = harness_attachments.image_pick_gate_for(config)
    assert gate.state == "supported"
    assert gate.images_allowed is True
    assert session_mod.image_input_declared(provider, config=config) is True

    # 自定义网关同名模型：显式 unknown 覆盖旧 chat_inline，附件判断必须回到未知
    # （保留未知，不写成不支持，也不继承官方目录的 imageInput=true）。
    custom_config = Config(base=tmp_path / "cfg2")
    _write_connections(session_mod.harness_root(custom_config), model=GPT_MODEL,
                       base_url=CUSTOM_BASE,
                       facts={"imageInput": {"state": "unknown", "source": "user"}})
    assert session_mod.image_input_declared(
        _Provider(base_url=CUSTOM_BASE, vision_same_as_chat=True), config=custom_config
    ) is None


# ------------------------------------------------ 7. 输出上限必须严格小于窗口
def test_output_limit_equal_to_or_above_window_is_refused_and_smaller_passes():
    equal = _Provider(context_window=8192, max_output_tokens=8192)
    args, refusal, facts = session_mod._model_limits(equal)
    assert refusal
    assert "输出上限必须小于上下文窗口" in refusal, refusal
    assert "自相矛盾" in refusal, refusal
    assert args == () and facts["effectiveOutput"] is None

    larger = _Provider(context_window=8192, max_output_tokens=16384)
    args, refusal, facts = session_mod._model_limits(larger)
    assert refusal
    assert "输出上限必须小于上下文窗口" in refusal, refusal
    assert "自相矛盾" in refusal, refusal
    assert args == () and facts["effectiveOutput"] is None

    smaller = _Provider(context_window=8192, max_output_tokens=4096)
    args, refusal, facts = session_mod._model_limits(smaller)
    assert refusal == ""
    assert _flag(args, session_mod.CONTEXT_WINDOW_FLAG) == "8192"
    assert _flag(args, session_mod.MAX_OUTPUT_TOKENS_FLAG) == "4096"
    assert facts["effectiveOutput"] == 4096


# ------------------------------------------------ 8. 旧 thinking/reasoning_effort 兼容解析
def test_legacy_disabled_thinking_turns_thinking_off_for_harness(tmp_path):
    provider = _Provider(
        model="deepseek-flash", base_url="https://api.deepseek.com/v1",
        thinking="disabled", reasoning_effort="low")
    facts = {"reasoningEfforts": ["low", "high"]}
    assert session_mod.reasoning_effort_arg(
        _Config(provider), facts, provider.model
    ) == (session_mod.REASONING_EFFORT_FLAG, "none")

    root = tmp_path / "saved"
    _write_connections(
        root, model="deepseek-flash", base_url="https://api.deepseek.com/v1",
        protocol="openai_chat",
        facts={"reasoningEfforts": {"value": ["low", "high"], "source": "provider"}})
    config = _Config(provider)
    args, _env, refusal = session_mod.provider_cli_detail(config, root=root)
    assert refusal == ""
    assert _flag(args, "--provider") == "openai_chat"
    assert _flag(args, session_mod.REASONING_EFFORT_FLAG) == "none"
    assert config.save_calls == 0, "旧配置兼容解析不得在启动时隐式写盘"


def test_legacy_enabled_thinking_keeps_only_a_legal_reasoning_effort():
    provider = _Provider(thinking="enabled", reasoning_effort="low")
    facts = {"reasoningEfforts": ["low", "high"]}
    assert session_mod.reasoning_effort_arg(
        _Config(provider), facts, provider.model
    ) == (session_mod.REASONING_EFFORT_FLAG, "low")

    provider.reasoning_effort = "bogus"
    assert session_mod.reasoning_effort_arg(
        _Config(provider), facts, provider.model) == ()


def test_legacy_auto_thinking_keeps_auto_as_no_flag():
    provider = _Provider(thinking="auto", reasoning_effort="high")
    facts = {"reasoningEfforts": ["low", "high"]}
    assert session_mod.reasoning_effort_arg(
        _Config(provider), facts, provider.model) == ()


def test_flat_reasoning_effort_always_overrides_legacy_provider_fields():
    facts = {"reasoningEfforts": ["low", "high"]}
    disabled = _Provider(thinking="disabled", reasoning_effort="low")
    assert session_mod.reasoning_effort_arg(
        _Config(disabled, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "high"}),
        facts, disabled.model) == (session_mod.REASONING_EFFORT_FLAG, "high")

    enabled = _Provider(thinking="enabled", reasoning_effort="low")
    assert session_mod.reasoning_effort_arg(
        _Config(enabled, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "none"}),
        facts, enabled.model) == (session_mod.REASONING_EFFORT_FLAG, "none")
    assert session_mod.reasoning_effort_arg(
        _Config(disabled, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "auto"}),
        facts, disabled.model) == ()


def test_legacy_effort_is_not_wrongly_inherited_after_switching_models():
    facts = {"reasoningEfforts": ["low", "high"]}
    provider_a = _Provider(thinking="disabled", reasoning_effort="low")
    config = _Config(provider_a)
    assert session_mod.reasoning_effort_arg(
        config, facts, provider_a.model) == (session_mod.REASONING_EFFORT_FLAG, "none")

    provider_b = _Provider(model="model-b", thinking="auto", reasoning_effort="low")
    config._provider = provider_b
    assert session_mod.reasoning_effort_arg(config, facts, "model-b") == ()

    provider_c = _Provider(model="model-c", thinking="enabled", reasoning_effort="low")
    assert session_mod.reasoning_effort_arg(
        _Config(provider_c), {"reasoningEfforts": ["high", "max"]}, "model-c") == ()
    assert session_mod.reasoning_effort_arg(_Config(provider_c), {}, "model-c") == ()


# ------------------------------------------------ 9. Anthropic/Gemini 不发送假 effort
def test_reasoning_effort_protocol_gate_matches_rust_wire_support():
    facts = {"reasoningEfforts": ["low", "high"]}
    for protocol in ("anthropic_messages", "gemini_generate_content",
                     "anthropic", "gemini"):
        provider = _Provider(protocol=protocol)
        config = _Config(provider, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "low"})
        assert session_mod.reasoning_effort_arg(
            config, facts, provider.model, protocol=protocol) == ()
        assert session_mod.reasoning_effort_arg(config, facts, provider.model) == ()
        assert session_mod.reasoning_effort_protocol_supported(protocol) is False
    for protocol in ("openai_chat", "openai_responses", "openai", "responses"):
        provider = _Provider(protocol=protocol)
        config = _Config(provider, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "low"})
        assert session_mod.reasoning_effort_arg(
            config, facts, provider.model, protocol=protocol) == (
                session_mod.REASONING_EFFORT_FLAG, "low")
        assert session_mod.reasoning_effort_arg(config, facts, provider.model) == (
            session_mod.REASONING_EFFORT_FLAG, "low")
        assert session_mod.reasoning_effort_protocol_supported(protocol) is True


def test_provider_cli_gates_on_saved_protocol_not_catalog_provider(tmp_path):
    facts = {"reasoningEfforts": {"value": ["low", "high"], "source": "provider"}}
    for index, protocol in enumerate(("anthropic_messages", "gemini_generate_content")):
        root = tmp_path / f"blocked-{index}"
        _write_connections(root, model=GPT_MODEL, base_url="https://api.openai.com/v1",
                           protocol=protocol, facts=facts)
        provider = _Provider(protocol="openai")
        config = _Config(provider, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "low"})
        args, _env, refusal = session_mod.provider_cli_detail(config, root=root)
        assert refusal == ""
        assert _flag(args, "--provider") == protocol
        assert session_mod.REASONING_EFFORT_FLAG not in args, (protocol, args)

    # 反向：baseUrl 指向 anthropic（目录 provider=anthropic），但真实协议是 openai_chat，
    # 必须仍按 openai_chat 发送 effort——不能拿 catalog provider 当协议。
    root = tmp_path / "allowed-anthropic-host"
    _write_connections(root, model="custom-openai-model",
                       base_url="https://api.anthropic.com/v1",
                       protocol="openai_chat", facts=facts)
    provider = _Provider(
        model="custom-openai-model", base_url="https://api.anthropic.com/v1",
        protocol="anthropic")
    config = _Config(provider, values={session_mod.REASONING_EFFORT_CONFIG_KEY: "low"})
    args, _env, refusal = session_mod.provider_cli_detail(config, root=root)
    assert refusal == ""
    assert _flag(args, "--provider") == "openai_chat"
    assert _flag(args, session_mod.REASONING_EFFORT_FLAG) == "low"
