# -*- coding: utf-8 -*-
"""已确认 DeepSeek 型号的内置适配器事实 fallback（空 `/models` 也不能丢思考档位）。

出处与边界：

* dsh DeepSeek 适配器（`packages/llm/llm-deepseek/src/common/model-info.ts:79-96`）在
  未禁用思考时内置 `off/low/high/max` 档位；这里只声明模型侧供应商档位
  `low/high/max`，`none/off` 由既有的思考开关/档位选择器另行表达。
* 低价 `/v1/models` 对 `deepseek-v4.1-flash` / `-1017` / `-1214` 只返回基础 id，
  端点没有可收的 facts；因此按**精确 id**提供内置适配器事实 fallback，不按名称前缀猜，
  也不伪造 models.dev 记录。
* `deepseek-v4.1-flash-1214` 的 `imageInput=true` 来自用户明确确认；其余两个型号的图片
  能力保持未声明。`toolCalling` 没有可核依据，不补；窗口/输出不填，留给用户覆盖与自动链。
* 事实来源仍是 `catalog`，所以合并优先级仍是 `user > provider > catalog`。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import model_caps, model_catalog  # noqa: E402

ADAPTER_MODELS = (
    "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1214",
)
IMAGE_CONFIRMED = "deepseek-v4.1-flash-1214"
BARE_ITEM = {"id": IMAGE_CONFIRMED, "name": "DS 1214", "created_at": 1766000000}


@pytest.fixture(autouse=True)
def _fresh_catalog():
    model_catalog.reset_cache()
    yield


@pytest.fixture(scope="module")
def app():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


class _Provider:
    def __init__(self, model=IMAGE_CONFIRMED,
                 base_url="https://api.deepseek.com/v1"):
        self.model = model
        self.base_url = base_url
        self.api_key = "test-only-not-a-real-key"
        self.api_key_ref = ""
        self.protocol = "openai"
        self.vision_same_as_chat = False
        self.vision_model = ""
        self.vision_base_url = ""
        self.vision_api_key = ""
        self.vision_api_key_ref = ""
        self.context_window = None
        self.max_output_tokens = None
        self.max_tokens = 2048
        self.max_tokens_explicit = False
        self.thinking_mode = ""


def _payload(args):
    tokens = list(args)
    assert session_mod.CAPABILITIES_FLAG in tokens, tokens
    return json.loads(tokens[tokens.index(session_mod.CAPABILITIES_FLAG) + 1])


def _bare_facts():
    return {key: {"state": "unknown", "source": model_caps.SOURCE_ABSENT}
            for key in model_caps.CONTRACT_KEYS}


# ---------------------------------------------------------------- 1. 事实本体
@pytest.mark.parametrize("model_id", ADAPTER_MODELS)
def test_confirmed_deepseek_models_get_exact_id_adapter_facts(model_id):
    assert model_catalog.lookup("deepseek", model_id) is None, (
        "内置适配器事实不是 models.dev 目录记录，不写进 catalog.json 的查询索引")
    for facts in (model_catalog.facts_for("deepseek", model_id),
                  model_catalog.facts_for_id(model_id)):
        assert facts["thinking"] == {"state": "supported", "source": "catalog"}
        assert facts["reasoningEfforts"] == {
            "value": ["low", "high", "max"], "source": "catalog"}
        assert "toolCalling" not in facts, "没有可核依据就不补工具调用"
        assert "contextWindow" not in facts and "maxOutputTokens" not in facts, (
            "窗口/输出不在这里编造，留给用户覆盖与后续自动链")


def test_only_the_user_confirmed_1214_declares_image_input():
    assert model_catalog.facts_for("deepseek", IMAGE_CONFIRMED)["imageInput"] == {
        "state": "supported", "source": "catalog"}
    assert model_catalog.facts_for_id(IMAGE_CONFIRMED)["imageInput"] == {
        "state": "supported", "source": "catalog"}
    for model_id in ("deepseek-v4.1-flash", "deepseek-v4.1-flash-1017"):
        assert "imageInput" not in model_catalog.facts_for("deepseek", model_id)
        assert "imageInput" not in model_catalog.facts_for_id(model_id)
        assert model_caps.state_of(
            model_catalog.facts_for_id(model_id), model_caps.IMAGE_KEY) is None


def test_adapter_fallback_never_lands_in_the_bundled_catalog_file():
    root = Path(__file__).resolve().parent.parent
    catalog = json.loads(
        (root / "pet" / "model_catalog" / "catalog.json").read_text(encoding="utf-8"))
    recorded = {(row["provider"], row["id"]) for row in catalog["models"]}
    for model_id in ADAPTER_MODELS:
        assert ("deepseek", model_id) not in recorded, "不伪造 models.dev 记录"


@pytest.mark.parametrize("model_id", [
    "deepseek-v4.1-flash-1215",
    "deepseek-v4.1-flash-1017-preview",
    "deepseek-v4.1-flash-",
    "deepseek-v4.1-flash-vision",
    "deepseek-v4.1",
    "deepseek-v4-flash",
    "deepseek-flash-extra",
])
def test_adapter_fallback_is_exact_id_only_and_never_follows_name_prefixes(model_id):
    assert model_catalog.facts_for("deepseek", model_id) == {}
    assert model_catalog.facts_for_id(model_id) == {}


def test_adapter_facts_are_not_claimed_for_an_unrelated_provider():
    assert model_catalog.facts_for("openai", IMAGE_CONFIRMED) == {}
    assert model_catalog.facts_for("zhipuai", "deepseek-v4.1-flash") == {}


def test_official_deepseek_flash_catalog_record_is_unchanged():
    expected = {
        "contextWindow": {"value": 1048576, "source": "catalog"},
        "maxOutputTokens": {"value": 393216, "source": "catalog"},
        "imageInput": {"state": "supported", "source": "catalog"},
        "toolCalling": {"state": "supported", "source": "catalog"},
        "thinking": {"state": "supported", "source": "catalog"},
        "reasoningEfforts": {"value": ["low", "high", "max"], "source": "catalog"},
    }
    assert model_catalog.facts_for("deepseek", "deepseek-flash") == expected
    assert model_catalog.facts_for_id("deepseek-flash") == expected


# ---------------------------------------------------------------- 2. 合并优先级
def test_merge_priority_stays_user_over_provider_over_adapter_catalog():
    catalog = model_catalog.facts_for_id(IMAGE_CONFIRMED)
    provider = {
        "thinking": {"state": "unsupported", "source": "provider"},
        "imageInput": {"state": "unsupported", "source": "provider"},
        "reasoningEfforts": {"value": ["low", "high"], "source": "provider"},
    }
    merged, _changed = model_caps.merge_facts({}, provider=provider, catalog=catalog)
    assert merged["thinking"] == provider["thinking"]
    assert merged["imageInput"] == provider["imageInput"]
    assert merged["reasoningEfforts"] == provider["reasoningEfforts"]

    existing_provider = {
        "thinking": {"state": "unsupported", "source": "provider"},
        "imageInput": {"state": "unsupported", "source": "provider"},
        "reasoningEfforts": {"value": ["low"], "source": "provider"},
    }
    kept, changed = model_caps.merge_facts(existing_provider, catalog=catalog)
    assert {key: kept[key] for key in existing_provider} == existing_provider
    assert changed == ()

    user = {
        "thinking": {"state": "unsupported", "source": "user"},
        "imageInput": {"state": "unsupported", "source": "user"},
        "reasoningEfforts": {"value": ["low"], "source": "user"},
    }
    merged_user, user_changed = model_caps.merge_facts(
        user, provider=provider, catalog=catalog)
    assert merged_user == user
    assert user_changed == ()


# ---------------------------------------------------------------- 3. 空 /models → 显示与能力声明
@pytest.mark.parametrize("model_id", ADAPTER_MODELS)
def test_effective_efforts_and_default_level_come_from_adapter_fallback(model_id):
    # 精确 id 的适配器默认在官方或兼容中转站都成立；其它裸模型 id 不套官方目录。
    assert model_caps.effective_efforts({}, model_id) == ("low", "high", "max")
    assert model_caps.effective_efforts({}, model_id, provider="deepseek") == (
        "low", "high", "max")
    assert model_caps.thinking_mode({}, model_id, provider="deepseek") == "effort"
    # 配置空串「自动」不表态；适配器事实没声明 default_level，显式模型默认也不编 high。
    assert model_caps.reasoning_effort_for(
        {}, "", model_id, provider="deepseek") is None
    assert model_caps.reasoning_effort_for(
        {}, model_caps.EFFORT_MODEL_DEFAULT, model_id, provider="deepseek") is None


def test_1214_with_empty_models_declares_image_and_efforts_in_capabilities():
    provider_facts = model_caps.provider_facts(BARE_ITEM)
    assert provider_facts == {}, "空 /models 只给基础 id，端点没有可收的事实"

    merged, changed = model_caps.merge_facts(
        _bare_facts(), provider=provider_facts,
        catalog=model_catalog.facts_for("deepseek", IMAGE_CONFIRMED))
    assert set(changed) == {"imageInput", "thinking", "reasoningEfforts"}, changed
    assert merged["imageInput"] == {"state": "supported", "source": "catalog"}
    assert merged["thinking"] == {"state": "supported", "source": "catalog"}
    assert merged["reasoningEfforts"] == {
        "value": ["low", "high", "max"], "source": "catalog"}

    payload = _payload(session_mod.capability_args(_Provider(), merged))
    assert payload == {
        "imageInput": True,
        "thinking": True,
        "reasoningEfforts": ["low", "high", "max"],
    }


@pytest.mark.parametrize("model_id", ["deepseek-v4.1-flash", "deepseek-v4.1-flash-1017"])
def test_base_and_1017_get_efforts_without_declaring_image(model_id):
    catalog = model_catalog.facts_for("deepseek", model_id)
    merged, _changed = model_caps.merge_facts(_bare_facts(), catalog=catalog)
    assert merged["thinking"] == {"state": "supported", "source": "catalog"}
    assert merged["reasoningEfforts"] == {
        "value": ["low", "high", "max"], "source": "catalog"}
    assert "imageInput" not in catalog
    assert model_caps.state_of(merged, model_caps.IMAGE_KEY) is None

    payload = _payload(session_mod.capability_args(
        _Provider(model=model_id, base_url="https://low-cost.example.invalid/v1"), merged))
    assert payload == {
        "thinking": True,
        "reasoningEfforts": ["low", "high", "max"],
    }, "未确认图片能力的型号不能声明 imageInput"


def test_menu_shows_builtin_efforts_for_1214_without_any_declared_facts(app):
    from PySide6.QtWidgets import QMenu

    from pet.assistant import model_switcher

    class _Config:
        def get(self, _key, default=None):
            return default

    class _Panel:
        config = _Config()

    menu = QMenu()
    try:
        model_switcher._add_effort_section(
            _Panel(), menu, {}, IMAGE_CONFIRMED, provider="deepseek")
        rows = [action for action in menu.actions() if action.data() is not None]
        assert [action.data() for action in rows] == ["", "none", "low", "high", "max"]
        assert [action.text() for action in rows] == ["自动", "关", "低", "高", "最大"]
        assert [action.isChecked() for action in rows] == [True, False, False, False, False]
    finally:
        menu.deleteLater()


def test_settings_shows_efforts_for_1214_and_writes_image_into_capabilities(app):
    from tests.test_assistant_model_input_declaration import FakeConnection

    connection = FakeConnection()
    connection.models_document = {
        "connections": [{
            "connectionId": "conn:one",
            "protocol": "openai_chat",
            "baseUrl": "https://api.deepseek.com/v1",
            "models": [],
        }],
        "assistantModelRef": {},
    }
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient

    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0")
    assert window.wait_for_idle()
    try:
        added = window.merge_discovered_models(
            [IMAGE_CONFIRMED], facts=[{"id": IMAGE_CONFIRMED, "facts": {}}])
        assert added == 1
        assert window.wait_for_idle()
        app.processEvents()

        editor = window.model_facts
        assert editor.effort_row.isHidden() is False
        options = [editor.effort_combo.itemData(i)
                   for i in range(editor.effort_combo.count())]
        assert options == ["", "none", "low", "high", "max"], options

        patches = [params["patch"] for method, params in connection.calls
                   if method == "config.patch"]
        assert patches, "空 /models 发现后必须落盘"
        rows = patches[-1]["connections"][0]["models"]
        facts = next(row["facts"] for row in rows if row["id"] == IMAGE_CONFIRMED)
        assert facts["imageInput"] == {"state": "supported", "source": "catalog"}
        assert facts["thinking"] == {"state": "supported", "source": "catalog"}
        assert facts["reasoningEfforts"] == {
            "value": ["low", "high", "max"], "source": "catalog"}
        assert "contextWindow" not in facts and "maxOutputTokens" not in facts, (
            "窗口/输出留给后续用户覆盖与自动链")
        assert model_caps.state_of(facts, model_caps.TOOL_KEY) is None, (
            "toolCalling 没有可核依据，保持未声明")

        payload = _payload(session_mod.capability_args(_Provider(), facts))
        assert payload == {
            "imageInput": True,
            "thinking": True,
            "reasoningEfforts": ["low", "high", "max"],
        }
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
