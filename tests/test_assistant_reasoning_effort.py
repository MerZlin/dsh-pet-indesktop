# -*- coding: utf-8 -*-
"""思考档位从内核接到产品：读声明、进命令行、顶栏可选（2026-11-24）。

内核那一侧已经成立（`crates/pet-harness/src/main.rs` 支持
``--reasoning-effort none|low|medium|high``，不传 = `Unspecified`、请求体一个字节不变；
`crates/pet-providers/src/capabilities.rs` 认 `reasoningEfforts`）。这一层只接三条线：

1. **读**：`model_caps.efforts_of` 把"这条模型声明过哪些档位"读出来，
   ``None``（老配置，什么都别声明）/ ``()``（写坏了，声明为空）/ 元组三态不许合并；
2. **声明**：档位与那三个布尔键走**同一个** `--capabilities` JSON，且布尔键的取值一位
   不变；
3. **选**：顶栏模型菜单里五档（自动 / 关 / 低 / 中 / 高）写进扁平配置键
   `chat_reasoning_effort`，启动参数只在真的选过档位时才多两个 token。

零行为变化那一半是本文件的底线：没选档位、或模型没声明档位时，命令行与请求体与今天
逐字节相同。
"""
from __future__ import annotations

import copy
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import model_caps  # noqa: E402

EFFORTS = model_caps.EFFORTS_KEY
FLAG = session_mod.CAPABILITIES_FLAG


# --------------------------------------------------------------- 替身
class _Provider:
    """一份**不读真实配置**的服务商替身（凭据是假的，绝不发请求）。"""

    base_url = "https://example.invalid/v1"
    model = "fake-model"
    api_key = "sk-test-only-not-a-real-key"
    api_key_ref = ""
    vision_same_as_chat = True
    vision_model = ""
    vision_base_url = ""
    vision_api_key = ""
    vision_api_key_ref = ""
    context_window = 65536
    max_output_tokens = None
    max_tokens = 2048
    max_tokens_explicit = False
    protocol = "openai"


class _Config:
    """`provider_cli_detail` 用到的那几个入口；`effort` 就是那个扁平配置键。"""

    dir = ""

    def __init__(self, provider=None, *, effort=None):
        self._provider = provider if provider is not None else _Provider()
        self.values = {} if effort is None else {session_mod.REASONING_EFFORT_CONFIG_KEY: effort}

    def chat_settings(self):
        provider = self._provider

        class _Settings:
            active_config = provider

        return _Settings()

    def resolve_api_key(self, provider):
        return "test-key"

    def get(self, key, default=None):
        return self.values.get(key, default)


def _payload(args):
    """`--capabilities` 那份 JSON（没有这个参数返回 ``None``）。"""
    tokens = list(args)
    if FLAG not in tokens:
        return None
    return json.loads(tokens[tokens.index(FLAG) + 1])


# --------------------------------------------------------------- ① 读声明
def test_efforts_of_reads_every_documented_shape():
    """四种写法都要认：带 `value` 的事实项、裸列表、逗号串、裸串。"""
    assert model_caps.efforts_of({EFFORTS: {"value": ["low", "high"], "source": "user"}}) == (
        "low", "high")
    assert model_caps.efforts_of({EFFORTS: {"value": "low,high"}}) == ("low", "high")
    assert model_caps.efforts_of({EFFORTS: ["low", "high"]}) == ("low", "high")
    assert model_caps.efforts_of({EFFORTS: "low,high"}) == ("low", "high")
    assert model_caps.efforts_of({EFFORTS: "low"}) == ("low",)


def test_the_three_answers_are_never_merged():
    """``None`` / ``()`` / 元组是三件事，任何一件塌到另一件都是缺陷。"""
    # None = 老配置里根本没这个键（调用方什么都别声明）
    assert model_caps.efforts_of(None) is None
    assert model_caps.efforts_of({}) is None
    assert model_caps.efforts_of({"imageInput": {"state": "supported"}}) is None
    assert model_caps.efforts_of("not-a-mapping") is None
    # () = 键在，但一个合法档位都读不出来（声明为空 = 这个模型不声明档位）
    assert model_caps.efforts_of({EFFORTS: []}) == ()
    assert model_caps.efforts_of({EFFORTS: ""}) == ()
    assert model_caps.efforts_of({EFFORTS: "hgih"}) == ()
    assert model_caps.efforts_of({EFFORTS: 5}) == ()
    assert model_caps.efforts_of({EFFORTS: None}) == ()
    assert model_caps.efforts_of({EFFORTS: {"value": None}}) == ()
    # 元组 = 声明过的档位
    assert model_caps.efforts_of({EFFORTS: ["low"]}) == ("low",)


def test_the_document_order_wins_and_only_known_levels_survive():
    """顺序照文档里的顺序（不重排成"高→低"），小写化、去重、白名单外的丢掉。

    白名单外的**单个元素**丢掉而不是整条作废：一份写坏了半格的事实不该让整个模型失声。
    """
    facts = {EFFORTS: ["high", "LOW", "high", "ultra", " medium ", 7, "none"]}
    assert model_caps.efforts_of(facts) == ("high", "low", "medium", "none")


def test_the_efforts_key_is_not_the_fourth_contract_key():
    """`reasoningEfforts` 不进 `CONTRACT_KEYS`：那个元组喂的是布尔三态判决。"""
    assert EFFORTS == "reasoningEfforts"
    assert EFFORTS not in model_caps.CONTRACT_KEYS
    assert len(model_caps.CONTRACT_KEYS) == 3
    # 布尔那条路完全看不见它（`declared_keys` / `capability_payload` 都不认它）
    facts = {EFFORTS: ["low"]}
    assert model_caps.declared_keys(facts) == ()
    assert model_caps.capability_payload(facts) is None


# --------------------------------------------------------------- ② 声明进命令行
def test_declared_levels_ride_in_the_same_capabilities_json():
    """档位与布尔键**同一个** `--capabilities`，只出现一次。"""
    facts = {"imageInput": {"state": "supported"}, EFFORTS: ["low", "high"]}
    args = session_mod.capability_args(_Provider(), facts)
    assert list(args).count(FLAG) == 1
    assert _payload(args) == {"imageInput": True, "reasoningEfforts": ["low", "high"]}


def test_a_model_whose_booleans_are_all_undeclared_still_declares_its_levels():
    """三个布尔键都是 unknown（`payload == {}`）+ 声明了档位 ⇒ 只声明档位。

    这一格不是"顺手加的"：新建模型时那三个键会被写成 unknown，若这里整条返回空元组，
    用户声明的档位就永远到不了 Harness（那条判据的第三个条件永远不成立）。
    """
    facts = {"imageInput": {"state": "unknown"}, "toolCalling": {"state": "unknown"},
             "thinking": {"state": "unknown"}, EFFORTS: "low,medium"}
    args = session_mod.capability_args(_Provider(), facts)
    assert _payload(args) == {"reasoningEfforts": ["low", "medium"]}, (
        "布尔键一个都不该出现在声明里（未声明 ≠ 不支持）")


def test_the_json_is_byte_identical_when_the_model_declares_no_levels():
    """没声明档位（键不存在 / 读不出）⇒ 与既有断言逐字节相同。"""
    provider = _Provider()
    base = {"imageInput": {"state": "supported"},
            "toolCalling": {"state": "unsupported"}}
    before = (FLAG, json.dumps({"imageInput": True, "toolCalling": False}))
    assert session_mod.capability_args(provider, base) == before
    assert session_mod.capability_args(provider, dict(base, **{EFFORTS: []})) == before
    assert session_mod.capability_args(provider, dict(base, **{EFFORTS: "hgih"})) == before
    # 老配置（一条契约键都没有）：沿用视觉路由那条旧声明，一个字节不变
    legacy = session_mod.capability_args(provider, {})
    assert legacy == session_mod.capability_args(provider, None)
    assert legacy == (FLAG, json.dumps({"imageInput": True}))
    # 三个布尔键都是 unknown 且没声明档位 ⇒ 一个 --capabilities 都不传（今天的行为）
    undeclared = {"imageInput": {"state": "unknown"}}
    assert session_mod.capability_args(provider, undeclared) == ()


def test_a_facts_table_with_only_efforts_still_declares_them():
    """只写了 `reasoningEfforts`、三个布尔键一个都没有时，档位**照样**要声明出去。

    这一格修的是一个死开关：`capability_payload` 在"没有任何契约键"时回 `None`，
    若照旧落进视觉路由那条退路，Rust 侧"发不发档位"的第三个条件（模型声明过这一档）
    永远不成立——用户在顶栏选了档位，Harness 却一次都不会写 `reasoning_effort`。
    """
    facts = {EFFORTS: ["high"]}
    assert _payload(session_mod.capability_args(_Provider(), facts)) == {EFFORTS: ["high"]}

    # 真正的"没有声明"（facts 缺失 / 空表 / 档位读不出来）仍然走视觉路由，一字节不变。
    for silent in (None, {}, {EFFORTS: []}, {EFFORTS: "hgih"}):
        assert _payload(session_mod.capability_args(_Provider(), silent)) == {
            "imageInput": True}


# --------------------------------------------------------------- ③ 档位落点
def test_reasoning_effort_arg_is_empty_for_auto_and_the_level_otherwise():
    assert session_mod.reasoning_effort_arg(_Config()) == ()
    assert session_mod.reasoning_effort_arg(_Config(effort="")) == ()
    for level in ("none", "low", "medium", "high"):
        assert session_mod.reasoning_effort_arg(_Config(effort=level)) == (
            session_mod.REASONING_EFFORT_FLAG, level)


@pytest.mark.parametrize("broken", ["hgih", "自动", " 低 ", "auto", None, 3, [], {}])
def test_a_broken_level_reads_as_auto_and_never_raises(broken):
    """写坏了按自动处理（不抛异常、也不猜一档）。"""
    assert session_mod.reasoning_effort_level(_Config(effort=broken)) == ""
    assert session_mod.reasoning_effort_arg(_Config(effort=broken)) == ()


@pytest.mark.parametrize("written", ["HIGH", " high ", "Low"])
def test_case_and_padding_are_the_same_word_not_a_different_value(written):
    """大小写/空白只是同一个词写歪了（与 `exec_tier` 同一口径），不是"别的值"。"""
    assert session_mod.reasoning_effort_level(_Config(effort=written)) == written.strip().lower()


def test_provider_cli_detail_adds_the_flag_only_when_a_level_was_chosen():
    """自动档 = 启动命令逐字节不变；选了档位才多两个 token。"""
    provider = _Provider()
    auto = session_mod.provider_cli_detail(_Config(provider))[0]
    explicit_auto = session_mod.provider_cli_detail(_Config(provider, effort=""))[0]
    assert auto == explicit_auto, "没设过与设成自动必须是同一条启动命令"
    assert session_mod.REASONING_EFFORT_FLAG not in auto

    chosen = session_mod.provider_cli_detail(_Config(provider, effort="low"))[0]
    assert chosen[:len(auto)] == auto, "新参数只能追加，既有参数一个都不许移动"
    assert chosen[len(auto):] == (session_mod.REASONING_EFFORT_FLAG, "low")
    for level in ("none", "medium", "high"):
        args = session_mod.provider_cli_detail(_Config(provider, effort=level))[0]
        assert args[len(auto):] == (session_mod.REASONING_EFFORT_FLAG, level)


# --------------------------------------------------------------- ④ 顶栏菜单
@pytest.fixture(scope="module")
def app():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


class _Connection:
    """`config.get` 的最小实现（菜单只读这一份连接目录）。"""

    def __init__(self, document):
        self.document = copy.deepcopy(document)
        self.revision = 3

    def call(self, method, params=None):
        if method == "config.get":
            return {"kind": "config.get", "namespace": "harness.connections", "present": True,
                    "revision": self.revision, "document": copy.deepcopy(self.document)}
        raise AssertionError(f"unexpected {method}")


class _MenuConfig:
    """扁平配置替身：`get` / `set` / `save` 就是菜单那一档真正用到的三个入口。"""

    dir = ""

    def __init__(self, effort=None, *, save_result=True):
        self.values = {} if effort is None else {session_mod.REASONING_EFFORT_CONFIG_KEY: effort}
        self.save_result = save_result
        self.saved = 0

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def save(self):
        self.saved += 1
        return self.save_result


class _Panel:
    def __init__(self, config):
        from pet.assistant.harness_config import HarnessConfigLink

        self.config = config
        self.connection = _Connection({
            "connections": [{
                "connectionId": "conn:main", "label": "主连接", "protocol": "openai_chat",
                "baseUrl": "https://main.example.invalid/v1",
                "models": [{"id": "gpt-6.2-sol", "facts": {}}],
            }],
            "assistantModelRef": {"connectionId": "conn:main", "modelId": "gpt-6.2-sol"},
        })
        self._config_link = lambda: HarnessConfigLink(lambda: self.connection)
        self.states: list[str] = []

    def _set_state(self, text, **_kwargs):
        self.states.append(text)

    def refresh_status(self):
        pass


def _menu(app, config):
    from PySide6.QtWidgets import QMenu

    from pet.assistant import model_switcher

    panel = _Panel(config)
    menu = QMenu()
    model_switcher.populate(panel, menu)
    return panel, menu, model_switcher


def _effort_actions(menu):
    return [action for action in menu.actions() if action.data() is not None]


def test_the_menu_offers_five_levels_after_the_model_rows(app):
    panel, menu, switcher = _menu(app, _MenuConfig())
    try:
        texts = [action.text() for action in menu.actions()]
        assert switcher.REASONING_EFFORT_SECTION in texts, texts
        rows = _effort_actions(menu)
        assert [action.text() for action in rows] == ["自动（不传）", "关", "低", "中", "高"]
        assert [action.data() for action in rows] == ["", "none", "low", "medium", "high"]
        assert all(action.isCheckable() for action in rows), "五档必须是可勾选的"
        assert [action.isChecked() for action in rows] == [True, False, False, False, False], (
            "没设过 ⇒ 自动档打勾")
        # 模型行在前、档位在后（顶栏第一件事仍然是选模型）
        assert texts.index("主连接 · gpt-6.2-sol") < texts.index(switcher.REASONING_EFFORT_SECTION)
    finally:
        menu.deleteLater()


def test_the_menu_checks_the_level_that_is_really_stored(app):
    for effort, expected in (("high", "高"), ("none", "关"), ("hgih", "自动（不传）")):
        panel, menu, _ = _menu(app, _MenuConfig(effort))
        try:
            checked = [action.text() for action in _effort_actions(menu) if action.isChecked()]
            assert checked == [expected], (effort, checked)
        finally:
            menu.deleteLater()


def test_choosing_a_level_writes_the_config_and_says_next_round(app):
    """点一档 ⇒ 走既有的 `set` + `save`；提示必须说"下一轮生效"，不许含糊成已生效。"""
    config = _MenuConfig()
    panel, menu, _ = _menu(app, config)
    try:
        target = next(action for action in _effort_actions(menu) if action.text() == "低")
        target.trigger()
        assert config.values[session_mod.REASONING_EFFORT_CONFIG_KEY] == "low"
        assert config.saved == 1
        assert panel.states[-1] == "已设为「低」，下一轮生效", panel.states
        assert "已生效" not in panel.states[-1], "档位是进程级的，说已生效就是骗人"
        # 五档互斥：勾只落在刚选的那一档上
        assert [action.isChecked() for action in _effort_actions(menu)] == [
            False, False, True, False, False]
    finally:
        menu.deleteLater()


def test_a_failed_save_never_claims_the_level_was_set(app):
    config = _MenuConfig(save_result=False)
    panel, menu, _ = _menu(app, config)
    try:
        target = next(action for action in _effort_actions(menu) if action.text() == "中")
        target.trigger()
        assert panel.states, "保存失败必须有一句可见的话"
        assert "已设为" not in panel.states[-1], panel.states
        assert "没有保存" in panel.states[-1], panel.states
    finally:
        menu.deleteLater()
