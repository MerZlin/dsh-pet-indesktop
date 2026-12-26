# -*- coding: utf-8 -*-
"""Task B：**自动模型事实**（随包已验证目录 + `/models` 实时元数据）与设置页简化。

用户口径（`PRODUCT-EXPANSION-REQUEST-2026-11-22.md` 末尾追加）：

- 普通用户最多只保留**可选上下文窗口覆盖**，默认自动识别、收进高级；
- **最大输出完全自动**，用户无需理解或填写；
- 不能长期摆「?」：用户覆盖 → 实时元数据 → **有来源/版本的已验证目录** → 私有端点一次性
  补全并保存；
- 目录里没有的模型**不按名字猜**，目录更新**不回写**历史快照。

本文件钉住三件事（都不联网：源是随包数据 + fixture）：

1. 目录自身的 schema / 来源 / 版本 / 摘要（`scripts/verify_model_catalog.py` 同一份判据）；
2. `/models` 的**真实元数据**（Gemini `inputTokenLimit`、OpenRouter/vLLM `context_length` /
   `max_model_len` / `top_provider.max_completion_tokens`）合并成 `source=provider` 的事实，
   且**不覆盖用户显式值**；
3. 普通模型页不再要求"最大输出"或三态能力；窗口覆盖只在自动链失败时可补，并真的保存/重开。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts")) if str(ROOT / "scripts") not in sys.path else None

from pet.assistant import model_caps  # noqa: E402
from pet.assistant import model_catalog  # noqa: E402

CATALOG_PATH = ROOT / "pet" / "model_catalog" / "catalog.json"


@pytest.fixture(scope="module")
def app():
    """真实的 `QApplication`（设置页要真的建控件；offscreen 平台）。"""
    from PySide6.QtWidgets import QApplication

    instance = QApplication.instance() or QApplication([])
    yield instance


# ---------------------------------------------------------------- 工具
def _catalog_json() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _api_fixture() -> dict:
    """一份**形状与 models.dev 一致**的最小源（数字是 fixture，不是模型事实）。"""
    return {
        "deepseek": {
            "id": "deepseek",
            "models": {
                "deepseek-flash": {
                    "id": "deepseek-flash",
                    "limit": {"context": 1048576, "output": 393216},
                    "tool_call": True,
                    "reasoning": True,
                    "reasoning_options": [
                        {"type": "toggle"},
                        {"type": "effort", "values": ["low", "high", "max"]},
                    ],
                    "modalities": {"input": ["text", "image"], "output": ["text"]},
                },
                "deepseek-v4-pro": {
                    "id": "deepseek-v4-pro",
                    "limit": {"context": 1048576, "output": 393216},
                    "tool_call": True,
                    "reasoning": True,
                    "modalities": {"input": ["text"], "output": ["text"]},
                },
            },
        },
        "openai": {
            "id": "openai",
            "models": {
                "gpt-4.1": {
                    "id": "gpt-4.1",
                    "limit": {"context": 1047576, "output": 32768},
                    "tool_call": True,
                    "reasoning": False,
                    "modalities": {"input": ["text", "image", "pdf"], "output": ["text"]},
                },
                "text-embedding-3-small": {
                    "id": "text-embedding-3-small",
                    "limit": {"context": 8191, "output": 1536},
                    "tool_call": False,
                    "reasoning": False,
                    "modalities": {"input": ["text"], "output": ["text"]},
                },
                "gpt-image-1": {
                    "id": "gpt-image-1",
                    "limit": {"context": 0, "output": 0},
                    "modalities": {"input": ["text"], "output": ["image"]},
                },
            },
        },
    }


# ================================================================ 1. 目录 schema
def test_the_bundled_catalog_passes_the_schema_and_carries_its_provenance():
    """随包目录必须过 schema，并且**自己带着**来源 / 版本 / 摘要。"""
    from verify_model_catalog import validate

    catalog = _catalog_json()
    assert validate(catalog) == [], validate(catalog)
    source = catalog["source"]
    assert source["id"] == "models.dev"
    assert source["url"].startswith("https://")
    assert len(source["sha256"]) == 64 and source["bytes"] > 0
    assert catalog["catalogVersion"], "目录要有版本（人读）"
    assert len(catalog["models"]) >= 10, "常用模型要真的收进来，不能是个空壳"


def test_the_catalog_covers_deepseek_and_gpt_the_way_users_actually_pick_them():
    """当前 DS / GPT 的常用模型要覆盖到（用户点名的那两家）；每条都有窗口。"""
    from verify_model_catalog import validate

    catalog = _catalog_json()
    assert validate(catalog) == []
    rows = {(row["provider"], row["id"]): row for row in catalog["models"]}
    deepseek = [key for key in rows if key[0] == "deepseek"]
    gpt = [key for key in rows if key[0] == "openai"]
    assert len(deepseek) >= 2, deepseek
    assert len(gpt) >= 6, gpt
    for key, row in rows.items():
        assert isinstance(row["contextWindow"], int) and row["contextWindow"] > 0, key
        assert row["source"] == catalog["source"]["id"], key
        assert row["sourceModel"].startswith(row["provider"] + "/"), key


def test_a_catalog_record_without_a_number_is_not_invented():
    """源里没有 output 的模型：目录里就**没有** maxOutputTokens（不是 0，不是猜）。"""
    from verify_model_catalog import validate

    catalog = _catalog_json()
    assert validate(catalog) == []
    for row in catalog["models"]:
        if "maxOutputTokens" in row:
            assert row["maxOutputTokens"] > 0, row


def test_the_generator_is_deterministic_and_skips_non_chat_records(tmp_path):
    """生成器：同一份源出同一份目录；embedding / 出图 / context=0 的模型不收。"""
    from build_model_catalog import build

    first = build(_api_fixture(), version="2026-11-23", fetched_at="2026-11-23",
                  raw_bytes=123, digest="a" * 64)
    second = build(_api_fixture(), version="2026-11-23", fetched_at="2026-11-23",
                   raw_bytes=123, digest="a" * 64)
    assert first == second
    ids = {(row["provider"], row["id"]) for row in first["models"]}
    assert ("deepseek", "deepseek-flash") in ids
    assert ("openai", "gpt-4.1") in ids
    assert ("openai", "text-embedding-3-small") not in ids, "embedding 不是聊天模型"
    assert ("openai", "gpt-image-1") not in ids, "出图模型没有聊天上下文"
    flash = next(row for row in first["models"] if row["id"] == "deepseek-flash")
    assert flash["contextWindow"] == 1048576
    assert flash["maxOutputTokens"] == 393216
    assert flash["capabilities"] == {
        "imageInput": True, "toolCalling": True, "thinking": True}
    assert flash["reasoningEfforts"] == ["low", "high", "max"], (
        "源里的 reasoning_options(effort) 必须进目录；没有项的模型不写这个键")
    pro = next(row for row in first["models"] if row["id"] == "deepseek-v4-pro")
    assert pro["capabilities"]["imageInput"] is False, "源里只有 text 输入 ⇒ 明确不支持"
    assert "reasoningEfforts" not in pro


def test_the_verifier_rejects_a_catalog_that_lost_its_source_or_invented_a_number():
    """没有来源 / 版本 / 摘要，或者窗口写了 0 ⇒ 校验必须红（这种目录不许进产物）。"""
    from verify_model_catalog import validate

    good = _catalog_json()
    broken = json.loads(json.dumps(good))
    broken["source"]["sha256"] = ""
    assert any("sha256" in line for line in validate(broken))

    broken = json.loads(json.dumps(good))
    broken["models"][0]["contextWindow"] = 0
    assert any("contextWindow" in line for line in validate(broken))

    broken = json.loads(json.dumps(good))
    broken["models"][0]["invented"] = 1
    assert any("多余的键" in line for line in validate(broken))


def test_the_catalog_reaches_the_product_through_exact_ids_only():
    """读侧：精确 id 命中才有事实；没收录的模型一律「不知道」，不按名字猜。"""
    model_catalog.reset_cache()
    assert model_catalog.state() == model_catalog.STATE_OK
    assert model_catalog.version()

    facts = model_catalog.facts_for("deepseek", "deepseek-flash")
    assert facts["contextWindow"]["value"] > 0
    assert facts["contextWindow"]["source"] == "catalog"
    assert facts["imageInput"]["state"] in ("supported", "unsupported")

    assert model_catalog.facts_for("deepseek", "deepseek-chat-2") == {}, (
        "目录里没有这条模型 ⇒ 不许按名字推一个窗口")
    assert model_catalog.facts_for("", "deepseek-flash") == {}
    assert model_catalog.facts_for("zhipuai", "glm-4.6") == {}, "没收录的服务商也不猜"


def test_the_preset_and_the_base_url_both_resolve_to_a_catalog_provider():
    """预设名与接口地址都能对上目录里的 provider；私有地址认不出就是空串。"""
    assert model_catalog.provider_for_preset("DeepSeek") == "deepseek"
    assert model_catalog.provider_for_preset("Gemini") == "google"
    assert model_catalog.provider_for_preset("自定义") == ""
    assert model_catalog.provider_for_base_url("https://api.deepseek.com/v1") == "deepseek"
    assert model_catalog.provider_for_base_url(
        "https://generativelanguage.googleapis.com/v1beta") == "google"
    assert model_catalog.provider_for_base_url("https://my-own.host/v1") == ""


# ================================================================ 2. /models 实时元数据
def test_openrouter_and_vllm_limits_become_provider_facts():
    """`/models` 一条记录里的真实字段 → 事实（`context_length` / `max_model_len` /
    `max_context_length` / `top_provider.max_completion_tokens` / `max_completion_tokens`）。"""
    openrouter = {
        "id": "deepseek/deepseek-flash",
        "context_length": 131072,
        "top_provider": {"max_completion_tokens": 8192},
        "architecture": {"input_modalities": ["text", "image"]},
        "supported_parameters": ["tools", "reasoning"],
    }
    facts = model_caps.provider_facts(openrouter)
    assert facts["contextWindow"] == {"value": 131072, "source": "provider"}
    assert facts["maxOutputTokens"] == {"value": 8192, "source": "provider"}
    assert facts["imageInput"] == {"state": "supported", "source": "provider"}
    assert facts["toolCalling"] == {"state": "supported", "source": "provider"}
    assert facts["thinking"] == {"state": "supported", "source": "provider"}

    vllm = {"id": "qwen2.5-7b-instruct", "max_model_len": 32768,
            "max_completion_tokens": 4096}
    facts = model_caps.provider_facts(vllm)
    assert facts["contextWindow"] == {"value": 32768, "source": "provider"}
    assert facts["maxOutputTokens"] == {"value": 4096, "source": "provider"}
    assert "imageInput" not in facts, "端点没说就别声明"

    other = {"id": "x", "max_context_length": 65536}
    assert model_caps.provider_facts(other)["contextWindow"]["value"] == 65536


def test_gemini_and_anthropic_entries_are_read_with_their_own_spellings():
    """Gemini：`inputTokenLimit` / `outputTokenLimit`；Anthropic/OpenAI：没有就是不知道。"""
    gemini = {"name": "models/gemini-2.5-pro", "inputTokenLimit": 1048576,
              "outputTokenLimit": 65536}
    facts = model_caps.provider_facts(gemini)
    assert facts["contextWindow"] == {"value": 1048576, "source": "provider"}
    assert facts["maxOutputTokens"] == {"value": 65536, "source": "provider"}

    openai = {"id": "gpt-4.1", "object": "model", "owned_by": "openai"}
    assert model_caps.provider_facts(openai) == {}, (
        "OpenAI 官方 /models 只给 id：客观读不到，就不许编")


def test_provider_effort_declarations_become_reasoning_efforts_facts():
    """DeepSeek 官方 /models 的 `effort.supported_levels` 与 models.dev 的
    `reasoning_options` 都是供应商对档位的声明，原样收进 facts（source=provider）。"""
    deepseek = {
        "id": "deepseek-flash",
        "name": "DeepSeek-V4.1-Flash",
        "context_window": 1048576,
        "max_output_tokens": 393216,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
    }
    facts = model_caps.provider_facts(deepseek)
    assert facts["contextWindow"] == {"value": 1048576, "source": "provider"}
    assert facts["maxOutputTokens"] == {"value": 393216, "source": "provider"}
    assert facts["imageInput"] == {"state": "supported", "source": "provider"}
    assert facts[model_caps.EFFORTS_KEY] == {
        "value": ["low", "high", "max"], "source": "provider", "default_level": "high"}
    # 声明的档位原样成为有效档位（不按模型名推）；空串自动不偷偷变成 high。
    assert model_caps.effective_efforts(
        facts, "deepseek-flash", provider="deepseek") == ("low", "high", "max")
    assert model_caps.reasoning_effort_for(
        facts, "", "deepseek-flash", provider="deepseek") is None
    assert model_caps.reasoning_effort_for(
        facts, model_caps.EFFORT_MODEL_DEFAULT, "deepseek-flash",
        provider="deepseek") == "high"

    # models.dev 的 reasoning_options 形状（OpenAI 系含 minimal/xhigh）。
    options = {
        "id": "gpt-6.2-sol",
        "reasoning_options": [
            {"type": "toggle"},
            {"type": "effort", "values": ["none", "minimal", "low", "medium", "high", "xhigh"]},
        ],
    }
    facts = model_caps.provider_facts(options)
    assert facts[model_caps.EFFORTS_KEY] == {
        "value": ["none", "minimal", "low", "medium", "high", "xhigh"], "source": "provider"}

    # 端点只给 id（如中转 poke2api）：绝不编档位。
    silent = {"id": "gpt-6.3-astra", "type": "model", "display_name": "GPT-6.3 Astra"}
    facts = model_caps.provider_facts(silent)
    assert model_caps.EFFORTS_KEY not in facts
    assert facts == {}


def test_provider_facts_never_stand_in_for_a_user_declaration():
    """合并：用户显式值**不覆盖**；provider 覆盖旧的 provider/catalog 值；目录只补空缺。"""
    user_facts = {
        "contextWindow": {"value": 65536, "source": "user"},
        "imageInput": {"state": "unsupported", "source": "user"},
    }
    provider = {
        "contextWindow": {"value": 131072, "source": "provider"},
        "maxOutputTokens": {"value": 8192, "source": "provider"},
        "imageInput": {"state": "supported", "source": "provider"},
    }
    catalog = {
        "maxOutputTokens": {"value": 4096, "source": "catalog"},
        "toolCalling": {"state": "supported", "source": "catalog"},
    }
    merged, filled = model_caps.merge_facts(user_facts, provider=provider, catalog=catalog)
    assert merged["contextWindow"] == {"value": 65536, "source": "user"}, "用户说过的话最大"
    assert merged["imageInput"] == {"state": "unsupported", "source": "user"}, (
        "用户显式声明的能力不许被端点回报顶掉")
    assert merged["maxOutputTokens"] == {"value": 8192, "source": "provider"}, (
        "provider 比目录新：输出上限取端点的")
    assert merged["toolCalling"] == {"state": "supported", "source": "catalog"}
    assert set(filled) == {"maxOutputTokens", "toolCalling"}, filled

    # catalog 只补空缺：已有 provider 的键不许被目录改回去
    merged2, filled2 = model_caps.merge_facts(
        {"maxOutputTokens": {"value": 8192, "source": "provider"}},
        provider={"maxOutputTokens": {"value": 8192, "source": "provider"}},
        catalog={"maxOutputTokens": {"value": 4096, "source": "catalog"}})
    assert merged2["maxOutputTokens"]["value"] == 8192
    assert filled2 == (), "目录压不过端点的回报，重复同一份值也不算改变"


# ================================================================ 2b. 用户配置 / 端点形状公共反例
def test_user_config_facts_survive_provider_and_catalog_merge_verbatim():
    """真实连接文档里的 `source=user-config` 与 `user` 同级：刷新不覆盖、回显/保存不回退。"""
    user_config = {
        "imageInput": {"state": "supported", "source": "user-config"},
        "contextWindow": {"value": 1048576, "source": "user-config"},
        "reasoningEfforts": {"value": ["low", "medium", "high"], "source": "user-config"},
    }
    snapshot = json.loads(json.dumps(user_config))
    provider = {
        "imageInput": {"state": "unsupported", "source": "provider"},
        "contextWindow": {"value": 131072, "source": "provider"},
        "reasoningEfforts": {"value": ["low"], "source": "provider"},
        "maxOutputTokens": {"value": 65536, "source": "provider"},
    }
    catalog = {
        "imageInput": {"state": "unsupported", "source": "catalog"},
        "contextWindow": {"value": 128000, "source": "catalog"},
        "reasoningEfforts": {"value": ["high"], "source": "catalog"},
        "toolCalling": {"state": "supported", "source": "catalog"},
    }

    merged, filled = model_caps.merge_facts(user_config, provider=provider, catalog=catalog)
    assert {key: merged[key] for key in snapshot} == snapshot, merged
    assert set(filled) == {"maxOutputTokens", "toolCalling"}, filled
    for key in snapshot:
        assert model_caps.source_of(merged, key) == model_caps.SOURCE_USER, key
    assert "图片：你自己填的" in model_caps.source_text(merged)

    rows = [{"id": "m", "facts": json.loads(json.dumps(user_config))}]
    merged_rows, changed = model_caps.merge_rows(
        rows, provider={"m": provider}, catalog={"m": catalog})
    merged_facts = merged_rows[0]["facts"]
    assert {key: merged_facts[key] for key in snapshot} == snapshot
    assert merged_facts["maxOutputTokens"] == provider["maxOutputTokens"]
    assert merged_facts["toolCalling"] == catalog["toolCalling"]
    assert set(changed) == {("m", "maxOutputTokens"), ("m", "toolCalling")}, changed
    assert {"imageInput", "contextWindow", "reasoningEfforts"}.isdisjoint(
        {key for _model, key in changed})
    # 不补不改时逐字返回原行（保存不把 user-config 改写/复制成别的来源）
    untouched = [{"id": "m", "facts": json.loads(json.dumps(user_config))}]
    same_rows, same_changed = model_caps.merge_rows(
        untouched, provider={"m": {"imageInput": {"state": "unsupported",
                                                  "source": "provider"}}},
        catalog={"m": {"contextWindow": {"value": 128000, "source": "catalog"}}})
    assert same_rows[0] is untouched[0]
    assert same_changed == ()
    assert same_rows[0]["facts"] == snapshot


def test_models_dev_modalities_shape_declares_image_input():
    """models.dev 形状 `modalities.input = [text, image]` 要读成 provider 事实。"""
    with_image = {"id": "m", "modalities": {"input": ["text", "image"], "output": ["text"]}}
    assert model_caps.provider_facts(with_image)["imageInput"] == {
        "state": "supported", "source": "provider"}
    text_only = {"id": "m", "modalities": {"input": ["text"], "output": ["text"]}}
    assert model_caps.provider_facts(text_only)["imageInput"] == {
        "state": "unsupported", "source": "provider"}


def test_object_modality_entries_are_tolerated_and_malformed_shapes_stay_undeclared():
    """`{'type': 'image'}` 对象模态要认；无法识别的形状保持未声明（不写成 unsupported）。"""
    objects = {"id": "m", "input_modalities": [{"type": "text"}, {"type": "image"}]}
    assert model_caps.provider_facts(objects)["imageInput"] == {
        "state": "supported", "source": "provider"}
    architecture_objects = {
        "id": "m",
        "architecture": {"input_modalities": [{"type": "image"}]},
    }
    assert model_caps.provider_facts(architecture_objects)["imageInput"] == {
        "state": "supported", "source": "provider"}
    nested_objects = {"id": "m", "modalities": {"input": [{"type": "image"}]}}
    assert model_caps.provider_facts(nested_objects)["imageInput"] == {
        "state": "supported", "source": "provider"}

    malformed = (
        {"id": "m", "input_modalities": [{"kind": "image"}]},
        {"id": "m", "input_modalities": [{"type": 123}]},
        {"id": "m", "input_modalities": [123]},
        {"id": "m", "input_modalities": [{"type": "text"}, {"kind": "image"}]},
        {"id": "m", "input_modalities": "image"},
        {"id": "m", "input_modalities": []},
        {"id": "m", "architecture": {"input_modalities": [{"kind": "image"}]}},
        {"id": "m", "modalities": {"input": "image"}},
        {"id": "m", "modalities": {"input": [None]}},
    )
    for entry in malformed:
        facts = model_caps.provider_facts(entry)
        assert "imageInput" not in facts, (
            f"无法识别的模态形状被写成了结论（应为未声明）：{entry} -> {facts}")


def test_explicit_capabilities_booleans_are_read_without_guessing_missing_keys():
    """`capabilities` 里明确的布尔声明要收；没写的键不猜，非布尔值不猜。"""
    entry = {
        "id": "m",
        "capabilities": {
            "imageInput": True,
            "toolCalling": False,
            "thinking": True,
        },
    }
    assert model_caps.provider_facts(entry) == {
        "imageInput": {"state": "supported", "source": "provider"},
        "toolCalling": {"state": "unsupported", "source": "provider"},
        "thinking": {"state": "supported", "source": "provider"},
    }
    partial = {"id": "m", "capabilities": {"imageInput": False}}
    assert model_caps.provider_facts(partial) == {
        "imageInput": {"state": "unsupported", "source": "provider"}}
    unreadable = {
        "id": "m",
        "capabilities": {"imageInput": "yes", "toolCalling": 1, "thinking": None},
    }
    assert "imageInput" not in model_caps.provider_facts(unreadable)
    assert "toolCalling" not in model_caps.provider_facts(unreadable)
    assert "thinking" not in model_caps.provider_facts(unreadable)
    assert model_caps.provider_facts({"id": "m", "capabilities": {}}) == {}
    # 明确的 capabilities 声明优先于模态/参数推断（同一份端点记录里以显式布尔为准）。
    conflict = {
        "id": "m",
        "modalities": {"input": ["text", "image"]},
        "supported_parameters": ["tools", "reasoning"],
        "capabilities": {"imageInput": False, "toolCalling": False, "thinking": False},
    }
    facts = model_caps.provider_facts(conflict)
    assert facts["imageInput"]["state"] == "unsupported"
    assert facts["toolCalling"]["state"] == "unsupported"
    assert facts["thinking"]["state"] == "unsupported"


def test_models_dev_limit_and_effort_shapes_only_follow_explicit_endpoint_fields():
    """models.dev 的显式 `limit.context` / `limit.output` 收下；缺少/坏形状不猜。"""
    facts = model_caps.provider_facts({
        "id": "m",
        "limit": {"context": 1048576, "output": 393216},
        "reasoning_options": [
            {"type": "toggle"},
            {"type": "effort", "values": ["low", "medium", "high"]},
        ],
    })
    assert facts["contextWindow"] == {"value": 1048576, "source": "provider"}
    assert facts["maxOutputTokens"] == {"value": 393216, "source": "provider"}
    assert facts[model_caps.EFFORTS_KEY] == {
        "value": ["low", "medium", "high"], "source": "provider"}

    for entry in (
        {"id": "m", "limit": {"input": 922000}},
        {"id": "m", "limit": {"context": 0, "output": -1}},
        {"id": "m", "limit": "1048576"},
        {"id": "m", "limit": {"context": {"value": 1048576}}},
        {"id": "m", "reasoning_options": [{"type": "toggle"}]},
        {"id": "m", "reasoning_options": [{"type": "effort", "values": ["bogus"]}]},
    ):
        facts = model_caps.provider_facts(entry)
        assert "contextWindow" not in facts, entry
        assert "maxOutputTokens" not in facts, entry
        assert model_caps.EFFORTS_KEY not in facts, entry


def test_empty_supported_parameters_do_not_declare_tools_or_thinking_unsupported():
    """空 `supported_parameters` / 空模态数组不当否定：不写 toolCalling/thinking=false。"""
    for entry in (
        {"id": "m", "supported_parameters": []},
        {"id": "m", "supported_parameters": ["", " "], "architecture": {"input_modalities": []}},
    ):
        assert model_caps.provider_facts(entry) == {}, entry
    # 非空明确列表仍按明确语义写（没有 tools / reasoning 就是 unsupported）
    explicit = model_caps.provider_facts({"id": "m", "supported_parameters": ["temperature"]})
    assert explicit["toolCalling"] == {"state": "unsupported", "source": "provider"}
    assert explicit["thinking"] == {"state": "unsupported", "source": "provider"}
    tools = model_caps.provider_facts({"id": "m", "supported_parameters": ["tools", "reasoning"]})
    assert tools["toolCalling"] == {"state": "supported", "source": "provider"}
    assert tools["thinking"] == {"state": "supported", "source": "provider"}


def test_empty_models_entries_write_no_facts():
    """空 `/models`（只有 id/name 或空容器）不写任何事实。"""
    for entry in (
        {"id": "m", "name": "M"},
        {"id": "m", "modalities": {}, "architecture": {}},
        {"id": "m", "capabilities": {}, "input_modalities": []},
    ):
        assert model_caps.provider_facts(entry) == {}, entry


def test_user_config_facts_echo_and_survive_catalog_save_and_discovery(app):
    """设置页回显 user-config 图片/窗口/档位；发现刷新与保存合并目录都不覆盖它们。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    user_config = {
        "imageInput": {"state": "supported", "source": "user-config"},
        "contextWindow": {"value": 500_000, "source": "user-config"},
        "reasoningEfforts": {
            "value": ["low", "medium", "high"], "source": "user-config"},
    }
    connection = FakeConnection()
    connection.models_document["connections"][0]["baseUrl"] = "https://api.deepseek.com/v1"
    connection.models_document["connections"][0]["models"] = [
        {"id": "deepseek-flash", "facts": json.loads(json.dumps(user_config))}]
    connection.models_document["assistantModelRef"]["modelId"] = "deepseek-flash"
    window = _build(connection)
    try:
        editor = window.model_facts
        assert editor.window_fact() == (500_000, model_caps.SOURCE_USER)
        assert editor.window_edit.text() == "500000"
        assert editor.auto_label.text() == ""
        assert editor.tristate_value(model_caps.IMAGE_KEY) is True
        assert editor.effort_row.isHidden() is False

        window.merge_discovered_models(
            ["deepseek-flash"],
            facts=[{"id": "deepseek-flash", "facts": {
                "imageInput": {"state": "unsupported", "source": "provider"},
                "contextWindow": {"value": 1048576, "source": "provider"},
                "reasoningEfforts": {"value": ["low"], "source": "provider"},
                "maxOutputTokens": {"value": 8192, "source": "provider"},
            }}])
        assert window.wait_for_idle()
        facts = _model_facts(_patched(connection), "deepseek-flash")
        for key, fact in user_config.items():
            assert facts[key] == fact, (key, facts)
        assert facts["maxOutputTokens"] == {"value": 8192, "source": "provider"}

        window._persist_document()
        assert window.wait_for_idle()
        facts = _model_facts(_patched(connection), "deepseek-flash")
        for key, fact in user_config.items():
            assert facts[key] == fact, (key, facts)
        assert facts["maxOutputTokens"]["value"] == 8192, "端点值不被目录改回"
    finally:
        window.deleteLater()


def test_a_newer_provider_report_corrects_an_older_auto_value():
    """同一格：老目录值 → 新端点值（端点更新）；端点没说的格**原样保留**旧值。"""
    stale = {"contextWindow": {"value": 128000, "source": "catalog"},
             "maxOutputTokens": {"value": 4096, "source": "catalog"}}
    merged, filled = model_caps.merge_facts(
        stale, provider={"contextWindow": {"value": 131072, "source": "provider"}})
    assert merged["contextWindow"] == {"value": 131072, "source": "provider"}
    assert merged["maxOutputTokens"] == {"value": 4096, "source": "catalog"}, (
        "端点没说输出 ⇒ 目录那个值继续用，不许清空")
    assert filled == ("contextWindow",)


# ================================================================ 3. 探测：id + 真实 facts
def test_the_probe_keeps_ids_and_the_real_facts_the_endpoint_declared():
    """探测结果同时给 id 与 facts（`source=provider`）；只有 id 的端点 facts 为空。"""
    from pet.assistant.ai_settings_client import probe_connection

    class _Response:
        def __init__(self, payload):
            self._body = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener_for(payload):
        def opener(_request, timeout=0):
            return _Response(payload)
        return opener

    openrouter = {"data": [
        {"id": "deepseek/deepseek-flash", "context_length": 131072,
         "top_provider": {"max_completion_tokens": 8192}},
        {"id": "some/unknown-model"},
    ]}
    result = probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://openrouter.example.invalid/v1"},
        api_key="k", opener=opener_for(openrouter), inference_probe=False)
    assert result.ok is True, result
    assert result.models == ["deepseek/deepseek-flash", "some/unknown-model"]
    facts = {row["id"]: row["facts"] for row in result.facts}
    assert facts["deepseek/deepseek-flash"]["contextWindow"] == {
        "value": 131072, "source": "provider"}
    assert facts["some/unknown-model"] == {}, "端点没给窗口就没有窗口这一格"

    gemini = {"models": [
        {"name": "models/gemini-2.5-pro", "inputTokenLimit": 1048576,
         "outputTokenLimit": 65536},
    ]}
    result = probe_connection(
        {"protocol": "gemini_generate_content",
         "baseUrl": "https://generativelanguage.googleapis.com/v1beta"},
        api_key="k", opener=opener_for(gemini), inference_probe=False)
    assert result.models == ["gemini-2.5-pro"], "前缀照旧剥掉"
    assert result.facts[0]["facts"]["contextWindow"]["value"] == 1048576
    assert result.facts[0]["facts"]["maxOutputTokens"]["value"] == 65536


def test_merge_rows_fills_only_the_gaps_and_keeps_user_values_verbatim():
    """按行合并：用户值一字不动，空缺由端点 facts 补上，并如实报出补了哪几格。"""
    rows = [
        {"id": "model-a", "facts": {"contextWindow": {"value": 64000, "source": "user"}}},
        {"id": "model-b", "facts": {}},
    ]
    facts_for = {
        "model-a": {"contextWindow": {"value": 131072, "source": "provider"}},
        "model-b": {"contextWindow": {"value": 131072, "source": "provider"}},
    }
    merged, changed = model_caps.merge_rows(rows, provider=facts_for)
    assert merged[0]["facts"]["contextWindow"] == {"value": 64000, "source": "user"}
    assert merged[1]["facts"]["contextWindow"] == {
        "value": 131072, "source": "provider"}
    assert changed == (("model-b", "contextWindow"),), changed
    assert rows[0]["facts"]["contextWindow"]["value"] == 64000, "不许改入参"


# ================================================================ 4. 普通模型页不再要"技术参数"
#: 页面上那两个（被删掉的）技术参数的 objectName。
OUTPUT_FIELD = "ai-settings-fact-maxOutputTokens"
WINDOW_FIELD = "ai-settings-fact-contextWindow"


def _line_edit(window, name):
    from PySide6.QtWidgets import QLineEdit

    return window.findChild(QLineEdit, name)


def _combo(window, name):
    from PySide6.QtWidgets import QComboBox

    return window.findChild(QComboBox, name)


def _build(connection):
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient

    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0")
    assert window.wait_for_idle(), "initial config load did not settle"
    return window


def _patched(connection) -> dict:
    return [params["patch"] for method, params in connection.calls
            if method == "config.patch"][-1]


def _model_facts(document: dict, model_id: str) -> dict:
    rows = (document.get("connections") or [{}])[0].get("models") or []
    return next((row.get("facts") or {} for row in rows if row.get("id") == model_id), {})


def test_the_model_page_keeps_max_output_auto_and_offers_tristate_capabilities(app):
    """最大输出仍是自动事实；三态能力给可访问的手动声明入口。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    window = _build(FakeConnection())
    try:
        assert _line_edit(window, OUTPUT_FIELD) is None, "最大输出是模型的自动事实，不该再问用户"
        assert _line_edit(window, WINDOW_FIELD) is not None, "窗口覆盖始终要有入口"
        for key in ("imageInput", "toolCalling", "thinking"):
            combo = _combo(window, f"ai-settings-fact-{key}")
            assert combo is not None and combo.accessibleName(), key
    finally:
        window.deleteLater()


def test_the_window_override_is_available_even_when_the_auto_chain_knows_it(app):
    """窗口手动覆盖始终可用：端点/目录知道或不知道都能覆盖与清除。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    window = _build(FakeConnection())
    try:
        editor = window.model_facts
        assert editor.offers_window_override() is True
        assert editor.window_row.isHidden() is False

        connection = FakeConnection()
        connection.models_document["connections"][0]["models"][0]["facts"] = {
            "contextWindow": {"value": 64000, "source": "user"}}
        other = _build(connection)
        try:
            assert other.model_facts.offers_window_override() is True
            assert other.model_facts.window_row.isHidden() is False
            assert _line_edit(other, WINDOW_FIELD).text() == "64000"
        finally:
            other.deleteLater()
    finally:
        window.deleteLater()


def test_a_model_the_catalog_knows_fills_window_automatically_but_allows_override(app):
    """随包目录认识的模型：窗口仍自动填（source=catalog），用户也可手动覆盖。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    connection = FakeConnection()
    connection.models_document["connections"][0]["baseUrl"] = "https://api.deepseek.com/v1"
    connection.models_document["connections"][0]["models"] = [
        {"id": "deepseek-flash", "facts": {}}]
    connection.models_document["assistantModelRef"]["modelId"] = "deepseek-flash"
    window = _build(connection)
    try:
        assert window.model_facts.offers_window_override() is True
        assert window.model_facts.window_row.isHidden() is False
        window._persist_document()      # 写一次：目录里的事实要真的落进文档
        assert window.wait_for_idle()
        facts = _model_facts(_patched(connection), "deepseek-flash")
        assert facts["contextWindow"]["value"] > 0
        assert facts["contextWindow"]["source"] == "catalog"
        assert facts["maxOutputTokens"]["source"] == "catalog", (
            "最大输出也来自目录：用户一个数都不用填")
        assert facts["imageInput"]["state"] in ("supported", "unsupported")
    finally:
        window.deleteLater()


def test_a_window_completion_saves_and_stays_editable(app):
    """手动补窗口 → `source=user` → 保存；重开回显同一值，仍可再次覆盖。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    connection = FakeConnection()
    window = _build(connection)
    try:
        field = _line_edit(window, WINDOW_FIELD)
        assert field is not None
        field.setText("131072")
        field.editingFinished.emit()        # 打完才写（一次按键一次 PATCH 不可接受）
        assert window.wait_for_idle()
        assert "已保存" in window.status.text(), window.status.text()
        facts = _model_facts(_patched(connection), "exact-model-a")
        assert facts["contextWindow"] == {"value": 131072, "source": "user"}
        assert "maxOutputTokens" not in facts, (
            "补窗口不许顺手编一个最大输出（那是自动链的事）")
    finally:
        window.deleteLater()

    reopened = _build(connection)
    try:
        assert reopened.model_facts.offers_window_override() is True
        assert reopened.model_facts.window_row.isHidden() is False
        assert _line_edit(reopened, WINDOW_FIELD).text() == "131072"
    finally:
        reopened.deleteLater()


def test_a_user_value_survives_the_catalog_and_the_endpoint(app):
    """用户显式值不被目录/端点顶掉：保存之后文档里仍是 source=user 的那一份。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    connection = FakeConnection()
    connection.models_document["connections"][0]["baseUrl"] = "https://api.deepseek.com/v1"
    connection.models_document["connections"][0]["models"] = [
        {"id": "deepseek-flash",
         "facts": {"contextWindow": {"value": 32768, "source": "user"}}}]
    connection.models_document["assistantModelRef"]["modelId"] = "deepseek-flash"
    window = _build(connection)
    try:
        window._persist_document()
        assert window.wait_for_idle()
        facts = _model_facts(_patched(connection), "deepseek-flash")
        assert facts["contextWindow"] == {"value": 32768, "source": "user"}, (
            "用户显式填过的窗口不许被目录改掉")
        assert facts["maxOutputTokens"]["source"] == "catalog", "没填的那一格才补"
    finally:
        window.deleteLater()


def test_a_probe_reports_facts_and_the_page_merges_them_without_touching_user_values(app):
    """`/models` 回来的是 id + 真实 facts；合并只补空缺，用户值一字不动。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    connection = FakeConnection()
    connection.models_document["connections"][0]["models"] = [
        {"id": "model-a", "facts": {"contextWindow": {"value": 64000, "source": "user"}}}]
    window = _build(connection)
    try:
        added = window.merge_discovered_models(
            ["model-a", "model-b"],
            facts=[{"id": "model-a", "facts": {"contextWindow": {"value": 131072,
                                                                 "source": "provider"}}},
                   {"id": "model-b", "facts": {"contextWindow": {"value": 131072,
                                                                "source": "provider"},
                                               "maxOutputTokens": {"value": 8192,
                                                                   "source": "provider"}}}])
        assert added == 1, "只新增了 model-b"
        assert window.wait_for_idle()
        document = _patched(connection)    # 发现即写盘：不用再点任何按钮
        rows = {row["id"]: row.get("facts") or {} for row in
                (document.get("connections") or [{}])[0]["models"]}
        assert rows["model-a"]["contextWindow"] == {"value": 64000, "source": "user"}
        assert rows["model-b"]["contextWindow"] == {"value": 131072, "source": "provider"}
        assert rows["model-b"]["maxOutputTokens"] == {"value": 8192, "source": "provider"}
    finally:
        window.deleteLater()


def test_the_protocol_hides_behind_the_preset_and_stays_for_private_endpoints(app):
    """协议跟着预设走（用户不必理解内部协议）；自定义连接仍能自己选。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    window = _build(FakeConnection())
    try:
        window.provider_combo.setCurrentText("DeepSeek")
        assert window.protocol_combo.isVisibleTo(window) is False, (
            "预设已经决定了协议，不该让用户理解它")
        window.provider_combo.setCurrentText("自定义")
        assert window.protocol_combo.isVisibleTo(window) is True, (
            "私有端点必须保留自己选协议的入口")
    finally:
        window.deleteLater()


def test_user_goals_permissions_and_the_key_row_are_still_there(app):
    """这次简化只动"技术参数"：密钥 / 验证 / 权限页一行不删。"""
    from tests.test_assistant_model_input_declaration import FakeConnection

    window = _build(FakeConnection())
    try:
        assert window.api_key_edit is not None, "密钥入口不许删"
        assert window.inference_probe_check is not None
        assert window.test_button is not None
        assert window.execution_page is not None, "对话偏好（权限/目标）那一页还在"
    finally:
        window.deleteLater()
