# -*- coding: utf-8 -*-
"""模型能力编辑层（三态 / 窗口覆盖 / 思考档位）公共反例与启动参数链。

实测低价 `/models` 只回 `id/name/created_at`：已确认 DeepSeek 精确 id 有内置适配器事实
（见 `test_assistant_model_adapter_facts.py`）；其余模型的能力事实只能由用户显式声明
（`source=user`）或既有目录/端点声明提供，不按模型名猜、不把「未声明/自动」伪造成支持。
全程不发起真实模型请求，凭据只用假值。
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QComboBox  # noqa: E402

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import model_caps  # noqa: E402
from pet.assistant.settings_sections import ModelFactsEditor  # noqa: E402

MODEL_ID = "deepseek-v4.1-flash-1018"
BARE_MODELS_ITEM = {"id": MODEL_ID, "name": "DS 1018", "created_at": 1766000000}


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


pytestmark = pytest.mark.usefixtures("app")


class FakeFlatConfig:
    """`chat_reasoning_effort` 扁平键的最小存储（get/set/save），不发任何请求。"""

    dir = ""

    def __init__(self, effort="", *, save_ok=True):
        self.values = {session_mod.REASONING_EFFORT_CONFIG_KEY: effort} if effort else {}
        self.save_ok = save_ok
        self.saved = 0

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def save(self):
        self.saved += 1
        return self.save_ok

    def capture_write_intent(self, key):
        return None

    def restore_without_intent(self, key, value, intent):
        if value is None:
            self.values.pop(key, None)
        else:
            self.values[key] = value


class FakeProvider:
    model = MODEL_ID
    base_url = "https://low-cost.example.invalid/v1"
    api_key = "fake-test-key-only"
    api_key_ref = ""
    protocol = "openai"
    vision_same_as_chat = False
    vision_model = ""
    vision_base_url = ""
    vision_api_key = ""
    vision_api_key_ref = ""
    context_window = 65536
    max_output_tokens = None
    max_tokens = 2048
    max_tokens_explicit = False


def _make_editor(facts=None, *, known=None, config=None, model=MODEL_ID):
    editor = ModelFactsEditor(self_disclosure=False, config=config)
    rows = [{"id": model, "facts": copy.deepcopy(facts or {})}] if model else []
    editor.reset(rows, model, connection="conn:low", known=known or {})
    editor.show()
    return editor


def _pick_data(combo: QComboBox, data) -> None:
    index = combo.findData(data)
    assert index >= 0, (data, [combo.itemData(i) for i in range(combo.count())])
    combo.setCurrentIndex(index)
    combo.activated.emit(index)


# ---------------------------------------------------------- 1. 图片三态与工具/思考同缺口
def test_bare_models_item_declares_nothing_and_user_declares_image_tristate():
    provider = model_caps.provider_facts(BARE_MODELS_ITEM)
    assert provider == {}, provider

    editor = _make_editor()
    try:
        combo = editor.tristate_combos[model_caps.IMAGE_KEY]
        assert combo is not None and combo.isEnabled()
        assert combo.findData(True) >= 0 and combo.findData(False) >= 0 and combo.findData(None) >= 0
        assert combo.accessibleName()
        assert editor.tristate_value(model_caps.IMAGE_KEY) is None

        _pick_data(combo, True)
        facts = editor.apply([{"id": MODEL_ID, "facts": {}}])[0]["facts"]
        assert facts[model_caps.IMAGE_KEY] == {"state": "supported", "source": "user"}
        cap_args = session_mod.capability_args(FakeProvider(), facts)
        assert json.loads(cap_args[1]) == {"imageInput": True}

        _pick_data(combo, False)
        facts = editor.apply([{"id": MODEL_ID, "facts": facts}])[0]["facts"]
        assert facts[model_caps.IMAGE_KEY] == {"state": "unsupported", "source": "user"}
        assert json.loads(session_mod.capability_args(FakeProvider(), facts)[1]) == {
            "imageInput": False}

        # 未声明 = 跟随自动来源：不写 unknown/user（那会永久挡住 provider/目录）；
        # 已有的用户覆盖被移除；没有自动事实时就一个 --capabilities 都不传。
        _pick_data(combo, None)
        facts = editor.apply([{"id": MODEL_ID, "facts": facts}])[0]["facts"]
        assert model_caps.IMAGE_KEY not in facts, facts
        assert model_caps.source_of(facts, model_caps.IMAGE_KEY) != model_caps.SOURCE_USER
        cap_args = session_mod.capability_args(FakeProvider(), facts)
        assert cap_args == (), cap_args
    finally:
        editor.deleteLater()


def test_tristate_undeclared_follows_auto_sources_and_never_writes_user_unknown():
    """「未声明」= 跟随自动来源：读 _known、清用户覆盖；真正锁定只有支持/不支持。"""
    known = {"m": {
        model_caps.IMAGE_KEY: {"state": "supported", "source": "catalog"},
        model_caps.TOOL_KEY: {"state": "unsupported", "source": "catalog"},
    }}
    editor = _make_editor(known=known, model="m")
    try:
        # 列表看到目录支持，编辑器也必须读同一份生效事实
        assert editor.tristate_value(model_caps.IMAGE_KEY) is True
        assert editor.tristate_combos[model_caps.IMAGE_KEY].currentData() is True
        assert editor.tristate_value(model_caps.TOOL_KEY) is False
        assert editor.set_tristate(model_caps.IMAGE_KEY, None) is True
        assert model_caps.IMAGE_KEY not in editor.edits.get(("conn:low", "m"), {})
        assert editor.tristate_value(model_caps.IMAGE_KEY) is True
        applied = editor.apply([{"id": "m", "facts": {}}])[0]["facts"]
        assert model_caps.IMAGE_KEY not in applied, "新选自动不许制造 unknown/user"
        # 选择支持/不支持才是用户锁定
        assert editor.set_tristate(model_caps.TOOL_KEY, True) is True
        locked = editor.apply([{"id": "m", "facts": {}}])[0]["facts"]
        assert locked[model_caps.TOOL_KEY] == {
            "state": "supported", "source": model_caps.SOURCE_USER}
    finally:
        editor.deleteLater()

    # 旧显式 unknown/user 如实显示为未声明；再选自动会移除那笔用户覆盖
    legacy = {model_caps.TOOL_KEY: {"state": "unknown", "source": "user"}}
    editor = _make_editor(legacy, known={"m": {model_caps.TOOL_KEY: {
        "state": "supported", "source": "catalog"}}}, model="m")
    try:
        assert editor.tristate_value(model_caps.TOOL_KEY) is None
        assert editor.set_tristate(model_caps.TOOL_KEY, None) is True
        applied = editor.apply([{"id": "m", "facts": copy.deepcopy(legacy)}])[0]["facts"]
        assert applied[model_caps.TOOL_KEY] == {
            "state": "supported", "source": "catalog"}
        assert model_caps.state_of(applied, model_caps.TOOL_KEY) is True
    finally:
        editor.deleteLater()

    # 已存在的 provider 事实不是用户覆盖：选自动不动它
    provider_fact = {model_caps.IMAGE_KEY: {"state": "supported", "source": "provider"}}
    editor = _make_editor(provider_fact, model="m")
    try:
        assert editor.set_tristate(model_caps.IMAGE_KEY, None) is True
        applied = editor.apply([{"id": "m", "facts": copy.deepcopy(provider_fact)}])[0]["facts"]
        assert applied[model_caps.IMAGE_KEY] == provider_fact[model_caps.IMAGE_KEY]
    finally:
        editor.deleteLater()

    # 新的 unknown/absent 登记也不是用户覆盖：选自动保留它，不删成空 facts 触发旧视觉回退
    absent = {
        model_caps.IMAGE_KEY: {"state": "unknown", "source": model_caps.SOURCE_ABSENT},
        model_caps.TOOL_KEY: {"state": "unknown", "source": model_caps.SOURCE_ABSENT},
        model_caps.THINKING_KEY: {"state": "unknown", "source": model_caps.SOURCE_ABSENT},
    }
    editor = _make_editor(absent, model="m")
    try:
        assert editor.set_tristate(model_caps.IMAGE_KEY, None) is True
        applied = editor.apply([{"id": "m", "facts": copy.deepcopy(absent)}])[0]["facts"]
        assert applied == absent
        assert model_caps.capability_payload(applied) == {}
    finally:
        editor.deleteLater()


def test_removing_user_tristate_lock_reopens_provider_and_catalog_refill():
    facts = {model_caps.IMAGE_KEY: {"state": "unsupported", "source": "user"}}
    editor = _make_editor(facts, known={"m": {}}, model="m")
    try:
        editor.set_tristate(model_caps.IMAGE_KEY, None)
        applied = editor.apply([{"id": "m", "facts": copy.deepcopy(facts)}])[0]["facts"]
        assert model_caps.IMAGE_KEY not in applied
        merged, changed = model_caps.merge_facts(
            applied,
            provider={model_caps.IMAGE_KEY: {"state": "supported", "source": "provider"}})
        assert model_caps.state_of(merged, model_caps.IMAGE_KEY) is True
        assert changed == (model_caps.IMAGE_KEY,)
    finally:
        editor.deleteLater()


def test_tool_and_thinking_tristate_share_the_same_editor_and_no_video_combo():
    editor = _make_editor()
    try:
        assert editor.tristate_combos[model_caps.TOOL_KEY] is not None
        assert editor.tristate_combos[model_caps.THINKING_KEY] is not None
        assert model_caps.VIDEO_KEY not in editor.tristate_combos
        editor.set_tristate(model_caps.TOOL_KEY, False)
        editor.set_tristate(model_caps.THINKING_KEY, True)
        facts = editor.apply([{"id": MODEL_ID, "facts": {}}])[0]["facts"]
        assert facts[model_caps.TOOL_KEY] == {"state": "unsupported", "source": "user"}
        assert facts[model_caps.THINKING_KEY] == {"state": "supported", "source": "user"}
        assert model_caps.VIDEO_KEY not in facts
        assert session_mod.capability_args(FakeProvider(), facts) == (
            session_mod.CAPABILITIES_FLAG,
            json.dumps({"toolCalling": False, "thinking": True}),
        )
    finally:
        editor.deleteLater()


# ---------------------------------------------------------- 2. source=user 不被空/冲突响应覆盖
def test_user_declarations_survive_merge_facts_against_empty_and_conflicting_blocks():
    user_facts = {
        model_caps.IMAGE_KEY: {"state": "supported", "source": "user"},
        model_caps.TOOL_KEY: {"state": "unsupported", "source": "user"},
        model_caps.THINKING_KEY: {"state": "unknown", "source": "user"},
        model_caps.CONTEXT_WINDOW_KEY: {"value": 500_000, "source": "user"},
        model_caps.EFFORTS_KEY: {"value": ["low", "medium", "high"], "source": "user"},
    }
    snapshot = copy.deepcopy(user_facts)
    for provider, catalog in ((None, None), ({}, {}), (
        model_caps.provider_facts(BARE_MODELS_ITEM),
        {model_caps.CONTEXT_WINDOW_KEY: {"value": 128_000, "source": "catalog"}},
    )):
        merged, changed = model_caps.merge_facts(user_facts, provider=provider, catalog=catalog)
        assert merged == snapshot, (provider, catalog, merged)
        assert changed == (), changed

    hostile_provider = {
        model_caps.IMAGE_KEY: {"state": "unsupported", "source": "provider"},
        model_caps.TOOL_KEY: {"state": "supported", "source": "provider"},
        model_caps.THINKING_KEY: {"state": "supported", "source": "provider"},
        model_caps.CONTEXT_WINDOW_KEY: {"value": 64_000, "source": "provider"},
        model_caps.EFFORTS_KEY: {"value": ["low"], "source": "provider"},
    }
    hostile_catalog = {k: copy.deepcopy(v) for k, v in hostile_provider.items()}
    merged, _ = model_caps.merge_facts(user_facts, provider=hostile_provider,
                                       catalog=hostile_catalog)
    assert merged == snapshot
    assert model_caps.state_of(merged, model_caps.IMAGE_KEY) is True
    assert model_caps.state_of(merged, model_caps.TOOL_KEY) is False
    assert model_caps.state_of(merged, model_caps.THINKING_KEY) is None
    assert model_caps.limit_value(merged, model_caps.CONTEXT_WINDOW_KEY) == 500_000
    assert model_caps.efforts_of(merged) == ("low", "medium", "high")

    # 用户声明的「空档位」与「未声明三态」本身也是 source=user 事实，不被空响应抹掉、读回不丢
    empty_levels = {model_caps.EFFORTS_KEY: {"value": [], "source": "user"}}
    merged_empty, _ = model_caps.merge_facts(
        empty_levels,
        provider={model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"}},
    )
    assert model_caps.efforts_of(merged_empty) == ()
    assert model_caps.source_of(merged_empty, model_caps.EFFORTS_KEY) == "user"


def test_user_config_facts_echo_as_user_and_apply_keeps_their_source():
    """连接文档里的 user-config 图片/窗口/档位按用户事实回显；编辑别的键不改写它们。"""
    user_config = {
        model_caps.IMAGE_KEY: {"state": "supported", "source": "user-config"},
        model_caps.CONTEXT_WINDOW_KEY: {"value": 1_048_576, "source": "user-config"},
        model_caps.EFFORTS_KEY: {
            "value": ["low", "medium", "high"], "source": "user-config"},
    }
    editor = _make_editor(user_config)
    try:
        assert editor.window_fact() == (1_048_576, model_caps.SOURCE_USER)
        assert editor.window_edit.text() == "1048576"
        assert editor.tristate_value(model_caps.IMAGE_KEY) is True
        assert editor.effort_row.isHidden() is False
        untouched = [{"id": MODEL_ID, "facts": copy.deepcopy(user_config)}]
        assert editor.apply(untouched)[0]["facts"] == user_config

        editor.set_tristate(model_caps.TOOL_KEY, False)
        applied = editor.apply([{"id": MODEL_ID, "facts": copy.deepcopy(user_config)}])[0]
        assert applied["facts"][model_caps.IMAGE_KEY] == user_config[model_caps.IMAGE_KEY]
        assert applied["facts"][model_caps.CONTEXT_WINDOW_KEY] == (
            user_config[model_caps.CONTEXT_WINDOW_KEY])
        assert applied["facts"][model_caps.EFFORTS_KEY] == user_config[model_caps.EFFORTS_KEY]
        assert applied["facts"][model_caps.TOOL_KEY] == {
            "state": "unsupported", "source": model_caps.SOURCE_USER}
    finally:
        editor.deleteLater()


# ---------------------------------------------------------- 3. 窗口始终可设 + 预设/自定义/清除
def test_window_is_always_editable_and_supports_preset_custom_and_clear():
    editor = _make_editor(
        facts={"contextWindow": {"value": 200_000, "source": "provider"}},
        known={"m": {}},
    )
    try:
        assert editor.offers_window_override() is True
        assert editor.window_row.isHidden() is False
        assert editor.window_edit.text() == "200000"

        editor.choose_window_preset(1_000_000)
        applied = editor.apply([{"id": MODEL_ID, "facts": editor._facts[MODEL_ID]}])[0]["facts"]
        assert applied["contextWindow"] == {"value": 1_000_000, "source": "user"}
        merged, _ = model_caps.merge_facts(
            applied, provider={"contextWindow": {"value": 64_000, "source": "provider"}})
        assert merged["contextWindow"]["value"] == 1_000_000

        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        editor.window_edit.setText("131072")
        custom_facts = editor.apply([{"id": MODEL_ID, "facts": {}}])[0]["facts"]
        assert custom_facts["contextWindow"] == {"value": 131_072, "source": "user"}

        for bad in ("abc", "0", "-1", "12.5"):
            editor.window_edit.setText(bad)
            assert editor.error_label.isVisible() is True
            kept = editor.apply([{"id": MODEL_ID, "facts": custom_facts}])[0]["facts"]
            assert kept["contextWindow"]["value"] == 131_072, bad

        editor.clear_window_override()
        # 原事实是 provider 自动基线：清除用户覆盖恢复基线，不弄成空白
        cleared = editor.apply([{"id": MODEL_ID, "facts": custom_facts}])[0]["facts"]
        assert cleared["contextWindow"] == {"value": 200_000, "source": "provider"}
        assert editor.error_label.isVisible() is False
        assert model_caps.limit_value(cleared, model_caps.CONTEXT_WINDOW_KEY) == 200_000
    finally:
        editor.deleteLater()


def test_window_unknown_auto_is_also_editable_from_the_start():
    editor = _make_editor(known={})
    try:
        assert editor.window_row.isHidden() is False
        assert editor.window_edit.isEnabled() is True
        editor.window_clear_button.click()
        editor.choose_window_preset(500_000)
        facts = editor.apply([{"id": MODEL_ID, "facts": {}}])[0]["facts"]
        assert facts["contextWindow"] == {"value": 500_000, "source": "user"}
    finally:
        editor.deleteLater()


# ---------------------------------------------------------- 4. 思考档位声明与当前选择 → 启动参数
def test_effort_declaration_and_choice_reach_reasoning_effort_arg(tmp_path):
    from pet.config import Config

    flat = Config(base=tmp_path / "flat-config")
    flat.set(session_mod.REASONING_EFFORT_CONFIG_KEY, "high")
    assert flat.save()
    editor = _make_editor(config=flat)
    try:
        # 未声明档位时：当前选择行不出现；即使残留 chat_reasoning_effort=high 也不发送
        assert editor.effort_row.isHidden() is True
        assert session_mod.reasoning_effort_arg(flat, {}, MODEL_ID) == ()

        low = editor.effort_decl_checks["low"]
        medium = editor.effort_decl_checks["medium"]
        high = editor.effort_decl_checks["high"]
        low.click()
        medium.click()
        high.click()

        facts = editor.apply([{"id": MODEL_ID, "facts": {}}])[0]["facts"]
        assert facts[model_caps.EFFORTS_KEY] == {
            "value": ["low", "medium", "high"], "source": "user"}
        assert editor.effort_row.isHidden() is False
        data_values = [editor.effort_combo.itemData(i)
                       for i in range(editor.effort_combo.count())]
        assert data_values == ["", "none", "low", "medium", "high"], data_values
        assert editor.effort_combo.accessibleName()

        _pick_data(editor.effort_combo, "low")
        assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY) == "low"
        assert session_mod.reasoning_effort_arg(flat, facts, MODEL_ID) == (
            session_mod.REASONING_EFFORT_FLAG, "low")

        # 落到真实启动链：sqlite 连接文档 + flat config → provider_cli_detail 出 argv
        document = {
            "connections": [{
                "connectionId": "conn:low", "protocol": "openai_chat",
                "baseUrl": FakeProvider.base_url,
                "models": [{"id": MODEL_ID, "facts": facts}],
            }],
            "assistantModelRef": {"connectionId": "conn:low", "modelId": MODEL_ID},
        }
        store = tmp_path / "harness-store"
        store.mkdir()
        with sqlite3.connect(store / "harness.sqlite3") as db:
            db.execute("CREATE TABLE config_documents (namespace TEXT, document TEXT)")
            db.execute("INSERT INTO config_documents VALUES (?, ?)",
                       ("harness.connections", json.dumps(document)))
        flat.set("assistant_harness_root", str(store))
        assert flat.save()
        fresh_config = Config(base=tmp_path / "flat-config")
        argv, _env, refusal = session_mod.provider_cli_detail(
            fresh_config, workspace=str(tmp_path))
        assert refusal == "", refusal
        assert argv[argv.index(session_mod.REASONING_EFFORT_FLAG) + 1] == "low"
        caps = json.loads(argv[argv.index(session_mod.CAPABILITIES_FLAG) + 1])
        assert caps[model_caps.EFFORTS_KEY] == ["low", "medium", "high"]

        # 选「自动」：写空串；空串不表态，不偷偷发 high（已有声明也一样）
        _pick_data(editor.effort_combo, "")
        assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY, "") == ""
        assert session_mod.reasoning_effort_arg(flat, facts, MODEL_ID) == ()

        # 清除用户声明（全部取消勾选）→ 声明行回隐藏、文档不再带 reasoningEfforts
        low.click()
        medium.click()
        high.click()
        cleared = editor.apply([{"id": MODEL_ID, "facts": {}}])[0]["facts"]
        assert model_caps.EFFORTS_KEY not in cleared
        assert editor.effort_row.isHidden() is True
        assert session_mod.reasoning_effort_arg(flat, cleared, MODEL_ID) == ()
    finally:
        editor.deleteLater()


def test_effort_choice_respects_existing_declaration_and_save_failure():
    existing = {model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"}}
    flat = FakeFlatConfig()
    editor = _make_editor(facts=existing, config=flat)
    try:
        assert editor.effort_row.isHidden() is False
        # 已有 provider 声明的用户未改声明：选择档位不强行把 facts 改成 user
        _pick_data(editor.effort_combo, "low")
        assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY) == "low"
        facts = editor.apply([{"id": MODEL_ID, "facts": existing}])[0]["facts"]
        assert facts[model_caps.EFFORTS_KEY]["source"] == "provider"
        assert session_mod.reasoning_effort_arg(flat, facts, MODEL_ID) == (
            session_mod.REASONING_EFFORT_FLAG, "low")
        # 配置里残留声明外的 medium（跨模型切过来）：不当成 high，也不发参数
        assert session_mod.reasoning_effort_arg(
            FakeFlatConfig(effort="medium"), facts, MODEL_ID) == ()

        failing = FakeFlatConfig(save_ok=False)
        editor.set_config(failing)
        assert editor.choose_effort("low") is False
        assert failing.values.get(session_mod.REASONING_EFFORT_CONFIG_KEY) != "low"
    finally:
        editor.deleteLater()


# ---------------------------------------------------------- 5. 空/坏输入不崩 + CAS 设置页链路
def test_effort_declaration_controls_cover_all_levels_and_preserve_existing_max():
    expected = tuple(level for level in model_caps.EFFORT_LEVELS if level != "none")
    editor = _make_editor()
    try:
        assert tuple(editor.effort_decl_checks) == expected
        assert expected == ("minimal", "low", "medium", "high", "xhigh", "max")
        editor.resize(560, 520)
        editor.show()
        QApplication.processEvents()
        rows = {box.y() for box in editor.effort_decl_checks.values()}
        assert len(rows) >= 2, f"六个档位挤在一行：{rows}"
        editor.set_effort_declaration(["minimal", "low", "high", "xhigh", "max"])
        facts = editor.apply([{"id": MODEL_ID, "facts": {}}])[0]["facts"]
        assert facts[model_caps.EFFORTS_KEY] == {
            "value": ["minimal", "low", "high", "xhigh", "max"],
            "source": model_caps.SOURCE_USER,
        }
    finally:
        editor.deleteLater()

    existing = {model_caps.EFFORTS_KEY: {"value": ["low", "high", "max"], "source": "provider"}}
    editor = _make_editor(existing)
    try:
        assert editor.effort_decl_checks["max"].isChecked() is True
        editor.effort_decl_checks["medium"].click()
        applied = editor.apply([{"id": MODEL_ID, "facts": copy.deepcopy(existing)}])[0]["facts"]
        assert applied[model_caps.EFFORTS_KEY] == {
            "value": ["low", "medium", "high", "max"], "source": model_caps.SOURCE_USER}
    finally:
        editor.deleteLater()


def test_thinking_unsupported_disables_effort_controls_and_request():
    facts = {
        model_caps.THINKING_KEY: {"state": "unsupported", "source": "user"},
        model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"},
    }
    flat = FakeFlatConfig("high")
    editor = _make_editor(facts=facts, config=flat)
    try:
        assert editor.effort_combo.isEnabled() is False
        assert all(not box.isEnabled() for box in editor.effort_decl_checks.values())
        assert editor.effort_row.isHidden() is False
        assert editor.effort_note.isHidden() is False
        assert "思考" in editor.effort_note.text()
        assert editor.choose_effort("low") is False
        assert flat.saved == 0
        assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY) == "high"
        assert editor.set_effort_declaration(["low"]) is False
        assert session_mod.reasoning_effort_arg(flat, facts, MODEL_ID) == ()
        assert model_caps.reasoning_effort_for(facts, "high", MODEL_ID) is None
        assert model_caps.reasoning_effort_for(facts, "none", MODEL_ID) is None
        assert model_caps.thinking_mode(facts, MODEL_ID) == "none"
    finally:
        editor.deleteLater()

    editor = _make_editor(facts={
        model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"}})
    try:
        assert editor.effort_combo.isEnabled() is True
        assert editor.set_tristate(model_caps.THINKING_KEY, False) is True
        assert editor.effort_combo.isEnabled() is False
        assert all(not box.isEnabled() for box in editor.effort_decl_checks.values())
    finally:
        editor.deleteLater()


def test_auto_and_invalid_residual_effort_never_send_a_level():
    declared = {model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"}}
    assert model_caps.reasoning_effort_for(declared, "") is None
    assert model_caps.reasoning_effort_for(declared, "auto") is None
    assert model_caps.reasoning_effort_for(declared, None) is None
    assert model_caps.reasoning_effort_for(declared, "max") is None
    assert model_caps.reasoning_effort_for(declared, "low") == "low"
    assert model_caps.reasoning_effort_for(declared, "none") == "none"
    assert session_mod.reasoning_effort_arg(FakeFlatConfig(""), declared, MODEL_ID) == ()
    assert session_mod.reasoning_effort_arg(FakeFlatConfig("medium"), declared, MODEL_ID) == ()
    flat = FakeFlatConfig("max")
    editor = _make_editor(facts=declared, config=flat)
    try:
        assert editor.effort_combo.currentData() == ""
        assert editor.effort_combo.isEnabled() is True
        assert session_mod.reasoning_effort_arg(flat, declared, MODEL_ID) == ()
    finally:
        editor.deleteLater()


def test_provider_default_level_is_kept_but_auto_never_becomes_explicit_high():
    entry = {
        "id": "deepseek-flash",
        "effort": {"supported_levels": ["low", "high", "max"], "default_level": "low"},
    }
    facts = model_caps.provider_facts(entry)
    assert facts[model_caps.EFFORTS_KEY]["value"] == ["low", "high", "max"]
    assert model_caps.default_effort_of(facts) == "low"
    assert model_caps.reasoning_effort_for(
        facts, "", "deepseek-flash", provider="deepseek") is None
    assert model_caps.reasoning_effort_for(
        facts, "auto", "deepseek-flash", provider="deepseek") is None
    assert model_caps.reasoning_effort_for(
        facts, model_caps.EFFORT_MODEL_DEFAULT, "deepseek-flash",
        provider="deepseek") == "low"
    assert model_caps.reasoning_effort_for(
        facts, "high", "deepseek-flash", provider="deepseek") == "high"
    provider = FakeProvider()
    provider.model = "deepseek-flash"
    provider.base_url = "https://custom.example.invalid/v1"
    args = session_mod.capability_args(provider, facts)
    payload = json.loads(args[args.index(session_mod.CAPABILITIES_FLAG) + 1])
    assert payload == {model_caps.EFFORTS_KEY: ["low", "high", "max"]}
    flat = FakeFlatConfig()
    editor = _make_editor(facts=facts, config=flat)
    try:
        values = [editor.effort_combo.itemData(i)
                  for i in range(editor.effort_combo.count())]
        assert model_caps.EFFORT_MODEL_DEFAULT in values
        assert editor.choose_effort(model_caps.EFFORT_MODEL_DEFAULT) is True
        assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY) == "default"
        assert editor.effort_combo.currentData() == model_caps.EFFORT_MODEL_DEFAULT
        assert session_mod.reasoning_effort_arg(flat, facts, "deepseek-flash") == (
            session_mod.REASONING_EFFORT_FLAG, "low")
    finally:
        editor.deleteLater()


def test_effective_efforts_never_matches_catalog_by_bare_id_without_provider():
    facts = {model_caps.THINKING_KEY: {"state": "supported"}}
    assert model_caps.effective_efforts(facts, "gpt-6.2-sol") == ()
    assert model_caps.effective_efforts(facts, "gpt-6.2-sol", provider="openai") == (
        "low", "medium", "high", "xhigh", "max")
    assert model_caps.effective_efforts(facts, "deepseek-flash") == ()
    assert model_caps.effective_efforts(facts, "deepseek-flash", provider="deepseek") == (
        "low", "high", "max")
    assert model_caps.thinking_mode(facts, "gpt-6.2-sol") == "switch"


def test_clear_commits_stops_old_window_clear_from_deleting_a_fetched_window():
    facts = {"contextWindow": {"value": 131_072, "source": model_caps.SOURCE_PROVIDER}}
    editor = _make_editor(facts=facts)
    try:
        editor.clear_window_override()
        first = editor.apply([{"id": MODEL_ID, "facts": facts}])[0]["facts"]
        assert "contextWindow" not in first
        # apply 只构造保存快照；保存尚未确认前草稿仍在，重试仍按原意应用
        assert editor.edits[("conn:low", MODEL_ID)]
        retried = editor.apply([{"id": MODEL_ID, "facts": facts}])[0]["facts"]
        assert "contextWindow" not in retried
        # 宿主在保存成功后结算
        editor.clear_commits([{"id": MODEL_ID, "facts": first}])
        assert editor.edits.get(("conn:low", MODEL_ID)) is None
        fetched = {"id": MODEL_ID, "facts": {
            "contextWindow": {"value": 512_000, "source": model_caps.SOURCE_PROVIDER}}}
        second = editor.apply([fetched])[0]["facts"]
        assert second["contextWindow"] == {
            "value": 512_000, "source": model_caps.SOURCE_PROVIDER}
    finally:
        editor.deleteLater()


def test_clear_commits_keeps_newer_drafts_and_accepts_a_document_snapshot():
    editor = _make_editor()
    try:
        editor.set_tristate(model_caps.IMAGE_KEY, True)
        snapshot = editor.apply([{"id": MODEL_ID, "facts": {}}])
        editor.set_tristate(model_caps.THINKING_KEY, False)
        other = {model_caps.IMAGE_KEY: {"state": "supported", "source": "user"}}
        editor.edits[("conn:other", MODEL_ID)] = copy.deepcopy(other)
        document = {"connections": [{
            "connectionId": "conn:low", "models": snapshot}]}
        # 文档快照不传 connection 时按编辑器当前连接对账，别的连接草稿不动
        editor.clear_commits(document)
        remaining = editor.edits[("conn:low", MODEL_ID)]
        assert model_caps.IMAGE_KEY not in remaining
        assert model_caps.THINKING_KEY in remaining
        assert editor.edits[("conn:other", MODEL_ID)] == other
    finally:
        editor.deleteLater()


def test_clear_commits_settles_other_connections_present_in_the_snapshot():
    editor = _make_editor()
    try:
        other_key = ("conn:other", MODEL_ID)
        editor.edits[other_key] = {
            model_caps.IMAGE_KEY: {"state": "supported", "source": "user"}}
        other_snapshot = editor.apply(
            [{"id": MODEL_ID, "facts": {}}], connection="conn:other")
        third_key = ("conn:third", MODEL_ID)
        editor.edits[third_key] = {
            model_caps.IMAGE_KEY: {"state": "unsupported", "source": "user"}}
        document = {"connections": [
            {"connectionId": "conn:low", "models": [{"id": MODEL_ID, "facts": {}}]},
            {"connectionId": "conn:other", "models": other_snapshot},
            {"connectionId": "conn:third", "models": [{"id": MODEL_ID, "facts": {}}]},
        ]}
        editor.clear_commits(document)
        assert other_key not in editor.edits
        assert third_key in editor.edits
    finally:
        editor.deleteLater()


def test_effort_protocol_gate_blocks_anthropic_and_gemini_until_openai():
    facts = {
        model_caps.THINKING_KEY: {"state": "supported", "source": "provider"},
        model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"},
    }
    for protocol in ("anthropic", "anthropic_messages", "gemini", "gemini_generate_content"):
        flat = FakeFlatConfig()
        editor = _make_editor(facts=facts, config=flat)
        try:
            editor.set_protocol(protocol)
            assert editor.effort_decl_row.isHidden() is True
            assert editor.effort_row.isHidden() is True
            assert all(not box.isEnabled() for box in editor.effort_decl_checks.values())
            assert editor.effort_combo.isEnabled() is False
            assert editor.effort_note.isHidden() is False
            assert "协议" in editor.effort_note.text()
            assert "思考档位" in editor.effort_note.text()
            # 程序路径也不能绕过：不落草稿、不写配置、不发信号
            assert editor.set_effort_declaration(["low", "high"]) is False
            assert editor.choose_effort("low") is False
            assert flat.saved == 0
            assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY) in (None, "")
            assert not editor.edits.get(("conn:low", MODEL_ID))
            # 切回 OpenAI：声明与当前档位完整恢复
            editor.set_protocol("openai_chat")
            assert editor.effort_decl_row.isHidden() is False
            assert editor.effort_row.isHidden() is False
            assert editor.effort_combo.isEnabled() is True
            assert editor.effort_note.isHidden() is True
            assert editor.set_effort_declaration(["low", "high"]) is True
            assert editor.choose_effort("low") is True
            assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY) == "low"
        finally:
            editor.deleteLater()


def test_effort_protocol_gate_keeps_openai_wire_and_short_names_working():
    facts = {
        model_caps.THINKING_KEY: {"state": "supported", "source": "provider"},
        model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"},
    }
    for protocol in ("openai_chat", "openai_responses", "openai", "responses", ""):
        flat = FakeFlatConfig()
        editor = _make_editor(facts=facts, config=flat)
        try:
            editor.set_protocol(protocol)
            assert editor.effort_decl_row.isHidden() is False, protocol
            assert editor.effort_row.isHidden() is False, protocol
            assert editor.effort_combo.isEnabled() is True, protocol
            assert editor.effort_note.isHidden() is True, protocol
            assert editor.set_effort_declaration(["low", "high"]) is True
            assert editor.choose_effort("low") is True
            assert flat.get(session_mod.REASONING_EFFORT_CONFIG_KEY) == "low"
        finally:
            editor.deleteLater()


def test_effort_protocol_gate_is_conservative_for_unknown_and_survives_model_reset():
    facts = {
        model_caps.THINKING_KEY: {"state": "supported", "source": "provider"},
        model_caps.EFFORTS_KEY: {"value": ["low", "high"], "source": "provider"},
    }
    flat = FakeFlatConfig()
    editor = _make_editor(facts=facts, config=flat)
    try:
        editor.set_protocol("mystery_wire_v9")
        assert editor.effort_decl_row.isHidden() is True
        assert editor.effort_row.isHidden() is True
        assert editor.effort_combo.isEnabled() is False
        assert editor.effort_note.isHidden() is False
        assert "未确认" in editor.effort_note.text()
        assert editor.choose_effort("low") is False
        assert flat.saved == 0
        # 切换模型（reset）后协议门控仍然生效，控件立即保持禁用
        editor.reset([{"id": "m-2", "facts": copy.deepcopy(facts)}], "m-2",
                     connection="conn:two", known={})
        assert editor.effort_row.isHidden() is True
        assert editor.effort_combo.isEnabled() is False
        assert editor.effort_note.isHidden() is False
        # 协议切回 OpenAI 后立即恢复
        editor.set_protocol("openai_chat")
        assert editor.effort_row.isHidden() is False
        assert editor.effort_combo.isEnabled() is True
        assert editor.effort_note.isHidden() is True
    finally:
        editor.deleteLater()


def test_clear_commits_keeps_a_clear_draft_until_the_commit_reflects_it():
    facts = {"contextWindow": {"value": 131_072, "source": model_caps.SOURCE_PROVIDER}}
    editor = _make_editor(facts=facts)
    try:
        editor.clear_window_override()
        # 提交快照里还是旧的 provider 值（这笔 clear 还没被应用）：草稿留着
        editor.clear_commits([{"id": MODEL_ID, "facts": copy.deepcopy(facts)}])
        assert model_caps.CONTEXT_WINDOW_KEY in editor.edits[("conn:low", MODEL_ID)]
    finally:
        editor.deleteLater()


def test_empty_and_corrupt_inputs_never_crash():
    editor = _make_editor()
    try:
        editor.reset([], "")
        assert editor.window_row.isHidden() is True
        assert editor.effort_row.isHidden() is True
        assert editor.apply([]) == []
        assert editor.set_tristate(model_caps.IMAGE_KEY, True) is False
        assert editor.choose_effort("ultra") is False
        assert editor.choose_effort(None) is True  # 自动

        broken = {
            model_caps.IMAGE_KEY: "not-a-fact",
            model_caps.CONTEXT_WINDOW_KEY: {"value": "huge"},
            model_caps.EFFORTS_KEY: 12345,
        }
        editor.reset([{"id": MODEL_ID, "facts": broken}], MODEL_ID)
        assert editor.tristate_value(model_caps.IMAGE_KEY) is None
        assert editor.window_edit.text() == ""
        assert session_mod.reasoning_effort_arg(FakeFlatConfig("ultra"), broken, MODEL_ID) == ()
    finally:
        editor.deleteLater()


def test_settings_page_persists_tristate_window_and_efforts_via_cas():
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient
    from tests.test_assistant_model_input_declaration import FakeConnection

    connection = FakeConnection()
    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0")
    assert window.wait_for_idle()
    try:
        editor = window.model_facts
        editor.select("exact-model-a")
        image_combo = window.findChild(QComboBox, "ai-settings-fact-imageInput")
        assert image_combo is not None
        _pick_data(image_combo, True)
        assert window.wait_for_idle()
        saved = [p["patch"] for m, p in connection.calls if m == "config.patch"][-1]
        facts = saved["connections"][0]["models"][0]["facts"]
        assert facts[model_caps.IMAGE_KEY] == {"state": "supported", "source": "user"}
        assert editor.window_row.isHidden() is False

        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        editor.window_edit.setText("262144")
        editor.window_edit.editingFinished.emit()
        assert window.wait_for_idle()
        saved = [p["patch"] for m, p in connection.calls if m == "config.patch"][-1]
        facts = saved["connections"][0]["models"][0]["facts"]
        assert facts[model_caps.CONTEXT_WINDOW_KEY] == {
            "value": 262_144, "source": "user"}

        editor.window_clear_button.click()
        assert window.wait_for_idle()
        saved = [p["patch"] for m, p in connection.calls if m == "config.patch"][-1]
        facts = saved["connections"][0]["models"][0]["facts"]
        assert "contextWindow" not in facts
        assert facts[model_caps.IMAGE_KEY]["state"] == "supported"
    finally:
        window.deleteLater()
