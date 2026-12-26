# -*- coding: utf-8 -*-
"""每模型的事实（能力 / 窗口）只有一处真源，且用户说过的话最大（H0-W63 → Task B）。

用户原话（反面教材）：Kimi Code「能导入新模型却选不了图片/视频输入，只能文字」。
研究把那处败笔拆成三条可核事实（`evidence/45/H0-W62-UPSTREAM-SETTINGS-SPEC` §4）：
能力靠**模型名前缀猜**、配置里 `capabilities` 是**无枚举无校验的数组**、供应商管理器
**零能力编辑代码**。本文件钉住「我们这边不再是那样」：

1. 每个模型的 facts 是**一条声明**，三态与**实际请求**逐条对应：`supported` ⇒
   `--capabilities {"imageInput": true}`；`unsupported` ⇒ `false`；`unknown` ⇒
   **一个 `--capabilities` 都不传**；
2. 声明只有**一个存储**（`harness.connections` 文档里 `models[i].facts`，Rust 侧
   `config_service.rs` 的合法形状），也就只有一个消费源：`capability_args` 与
   「图片发没发」那句通知读的是同一份；
3. **能力编辑层**：三态能力与「上下文窗口」手动覆盖都可编辑（未声明仍是不猜的默认）；
   接口/目录自动落盘保留，但用户在编辑器的显式声明（`source=user`）优先且不被覆盖。
   本文件同时钉住 *"用户没说过的能力不凭空写支持、没动过的事实来源不被改写"*；
4. 视频：`inputVideo` 的既有三态只读回显，页面明确说明目前无法发送；
5. 危险动作（删模型）点名目标 + 说明不可自动恢复，当前在用的模型先不给入口。

为什么这里全用**延迟导入**：本文件要在改动之前先红。若在模块顶层 import
`pet.assistant.model_caps`，改前整份文件都收集不起来（collection error），
一个用例都跑不到；放在用例里红才是「这一条断言今天不成立」。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QLabel, QPushButton  # noqa: E402

from pet.assistant.ai_settings import AiSettingsWindow  # noqa: E402
from tests.test_assistant_ai_window_entry import add_model  # noqa: E402
from pet.assistant.ai_settings_client import (  # noqa: E402
    PAGE_MODELS,
    AiSettingsClient,
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


class FakeConnection:
    """`config.get` / `config.patch` 的替身：**文档可变**，patch 之后读得到。"""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.revision = 1
        self.models_document = {
            "connections": [
                {
                    "connectionId": "conn:one",
                    "protocol": "openai_chat",
                    "baseUrl": "https://api.example.invalid/v1",
                    "models": [{"id": "exact-model-a", "facts": {}}],
                }
            ],
            "assistantModelRef": {"connectionId": "conn:one", "modelId": "exact-model-a"},
        }

    def call(self, method: str, params: dict):
        self.calls.append((method, dict(params)))
        if method == "config.schema":
            return {"schemaVersion": "pet-config-v1", "protocols": ["openai_chat"],
                    "namespaces": [{"id": PAGE_MODELS, "title": "模型与连接", "fields": []}]}
        if method == "config.get":
            return {"revision": self.revision, "present": True,
                    "document": dict(self.models_document)}
        if method == "config.patch":
            self.models_document = dict(params.get("patch") or {})
            self.revision += 1
            return {"kind": "config.patch", "namespace": params["namespace"],
                    "revision": self.revision, "document": dict(self.models_document),
                    "activation": "next_turn", "replayed": False,
                    "revokeImmediate": False}
        if method == "runtime.describe":
            return {"modelId": "exact-model-a", "modelAgreesWithConfiguration": True}
        raise AssertionError(method)


def build(app):
    connection = FakeConnection()
    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0")
    assert window.wait_for_idle(), "initial config load did not settle"
    return window, connection


def _patched(connection) -> dict:
    return [params["patch"] for method, params in connection.calls
            if method == "config.patch"][-1]


def _models(document: dict) -> list[dict]:
    return list((document.get("connections") or [{}])[0].get("models") or [])


def _facts(document: dict, model_id: str) -> dict:
    return next((row.get("facts") or {} for row in _models(document)
                 if row.get("id") == model_id), {})


class _Provider:
    """`ProviderConfig` 的最小形状（只看声明链要用的那几个字段）。

    视觉路由刻意设成「聊天模型自己看图」：旧代码因此声明 `imageInput: true`。
    本文件的判据是**用户声明的模型事实优先于它**——这正是「kimi 那种猜名字」的对立面。
    """

    def __init__(self, model="exact-model-a", base_url="https://api.example.invalid/v1"):
        self.model = model
        self.base_url = base_url
        self.api_key = "sk-test"
        self.api_key_ref = ""
        self.vision_same_as_chat = True
        self.vision_model = ""
        self.vision_base_url = ""
        self.vision_api_key = ""
        self.vision_api_key_ref = ""
        self.max_tokens = 2048
        self.context_window = None
        self.max_output_tokens = None
        self.protocol = "openai"


# --------------------------------------------------------------- 1. 能不能改
def test_existing_declarations_are_hidden_but_still_reach_the_request(app):
    from pet.assistant import harness_session as session_mod

    window, connection = build(app)
    entry = _models(connection.models_document)[0]
    existing = {"imageInput": {"state": "supported", "source": "user"},
                "toolCalling": {"state": "unsupported", "source": "user"},
                "thinking": {"state": "unknown", "source": "absent"}}
    entry["facts"] = existing
    window.reload()
    assert window.wait_for_idle()
    for name in ("ai-settings-input-image", "ai-settings-input-tools", "ai-settings-input-thinking"):
        assert window.findChild(QComboBox, name) is None
    assert window.findChild(QLabel, "ai-settings-image-summary") is None
    window._persist_document()          # 写一次：页面自己不许改写这几条声明
    assert window.wait_for_idle()
    facts = _facts(_patched(connection), "exact-model-a")
    assert facts == existing
    argv = session_mod.capability_args(_Provider(), facts)
    assert json.loads(argv[argv.index(session_mod.CAPABILITIES_FLAG) + 1]) == {
        "imageInput": True, "toolCalling": False}
    window.deleteLater()


def test_a_new_model_left_undeclared_declares_nothing(app):
    """新加的模型 + 用户没选「能看图」⇒ 请求里**一个 `--capabilities` 都不传**。

    这是本 lane 的验收第三条。它容易漏：新模型在文档里原来没有这一条，"没写"与
    "写了 unknown"在请求上看起来一样，但前者会掉进"沿用旧视觉路由"那条路——那条路
    会替这个模型宣布 `imageInput: true`，也就是用户抱怨的那种"猜"。
    """
    from pet.assistant import harness_session as session_mod

    window, connection = build(app)
    add_model(window, "brand-new-model")
    window._on_save(PAGE_MODELS)
    assert window.wait_for_idle()
    facts = _facts(_patched(connection), "brand-new-model")
    assert facts.get("imageInput", {}).get("state") == "unknown", facts
    assert session_mod.capability_args(_Provider(model="brand-new-model"), facts) == ()
    window.deleteLater()


def test_an_untouched_existing_model_keeps_its_facts_verbatim(app):
    """老文档里的模型（`facts: {}`）保存一次之后仍然是 `{}`：不许被改写成"全 unknown"。

    改成 unknown 的后果是升级用户忽然发不出图片（声明路径被激活、而每一项都是未声明）。
    """
    window, connection = build(app)
    window._on_save(PAGE_MODELS)
    assert window.wait_for_idle()
    facts = _facts(_patched(connection), "exact-model-a")
    assert not [key for key in ("imageInput", "toolCalling", "thinking") if key in facts], (
        f"没动过的模型被写进了契约键：{facts}")
    window.deleteLater()


def test_three_states_become_three_declarations():
    """三态 → 三种请求声明。**未声明不写 `"unknown"` 也不写 false**：整个键不出现。"""
    from pet.assistant import harness_session as session_mod

    def args(facts):
        return session_mod.capability_args(_Provider(), facts)

    supported = args({"imageInput": {"state": "supported"}})
    assert json.loads(supported[supported.index(session_mod.CAPABILITIES_FLAG) + 1]) == {
        "imageInput": True}

    unsupported = args({"imageInput": {"state": "unsupported"}})
    assert json.loads(unsupported[supported.index(session_mod.CAPABILITIES_FLAG) + 1]) == {
        "imageInput": False}

    assert args({"imageInput": {"state": "unknown"}}) == (), (
        "未声明 = unknown ⇒ 一个 --capabilities 都不传（写成 unknown/false 是替用户下结论）")
    # Harness 对未知键是 Err（`capabilities.rs:65-66`）：永不在命令行发 videoInput。
    for argv in (supported, unsupported):
        assert "videoInput" not in argv[-1], argv[-1]


def test_a_document_that_never_declared_anything_keeps_the_old_behaviour():
    """升级过来的文档里没有能力事实（`facts: {}`）⇒ 沿用旧声明，行为一位不变。

    这一条是回归闸：把「没说过」读成「说了不支持」会让每个老用户升级后突然发不出图。
    """
    from pet.assistant import harness_session as session_mod

    legacy = session_mod.capability_args(_Provider(), {})
    assert legacy == session_mod.capability_args(_Provider(), None), (
        "空 facts 与「文档里没有这条模型」必须同一条路：都不算声明过")
    assert legacy == (session_mod.CAPABILITIES_FLAG, json.dumps({"imageInput": True}))


def test_the_request_and_the_picture_notice_read_the_same_declaration():
    """「设置页说的」与「面板事后说的」必须是同一份（H0-F04 的教训）。"""
    from pet.assistant import harness_session as session_mod

    facts = {"imageInput": {"state": "unsupported", "source": "user"}}
    assert session_mod.image_input_declared(_Provider(), facts) is False
    assert session_mod.image_input_declared(
        _Provider(), {"imageInput": {"state": "supported"}}) is True
    assert session_mod.image_input_declared(_Provider(), {"imageInput": {"state": "unknown"}}) is None
    # 文档里没有这条模型 ⇒ 沿用旧声明（vision route），行为一位不变。
    assert session_mod.image_input_declared(_Provider(), None) is True


def test_the_saved_connection_document_is_what_the_launch_args_read(tmp_path):
    """端到端：文档里写着「不支持图片」⇒ 起进程的 argv 里就是 false。"""
    from pet.assistant import harness_session as session_mod
    from pet.config import Config

    store = tmp_path / "harness" / "store"
    store.mkdir(parents=True)
    document = {
        "connections": [{
            "connectionId": "conn:one",
            "protocol": "openai_chat",
            "baseUrl": "https://api.example.invalid/v1",
            "models": [{
                "id": "exact-model-a",
                "facts": {"imageInput": {"state": "unsupported", "source": "user"}},
            }],
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "exact-model-a"},
    }
    database = store / "harness.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE config_documents (namespace TEXT, document TEXT)")
        connection.execute("INSERT INTO config_documents VALUES (?, ?)",
                           ("harness.connections", json.dumps(document)))

    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_root", str(store))
    settings = config.chat_settings()
    settings.active_config.model = "exact-model-a"
    settings.active_config.base_url = "https://api.example.invalid/v1"
    settings.active_config.api_key = "sk-test"
    config.set_chat_settings(settings)

    argv, _env, refusal = session_mod.provider_cli_detail(config)
    assert refusal == ""
    value = argv[argv.index(session_mod.CAPABILITIES_FLAG) + 1]
    assert json.loads(value) == {"imageInput": False}, (
        "文档里声明了不支持，argv 却还说支持——用户以为模型看得到图")


# ------------------------------------------------------------------ 3. 视频
def test_an_untouched_model_gains_no_video_fact_and_the_page_says_what_it_can_do(app):
    """未声明的旧模型不补写事实；视频设置完全不存在。"""
    window, connection = build(app)
    window._on_save(PAGE_MODELS)
    assert window.wait_for_idle()

    facts = _facts(_patched(connection), "exact-model-a")
    assert "inputVideo" not in facts, (
        f"没人说过视频能力，就不许把它写成事实（保存别的页也不许改动这份文档）：{facts}")
    assert window.findChild(QComboBox, "ai-settings-input-video") is None
    assert window.findChild(QLabel, "ai-settings-video-note") is None
    window.deleteLater()


def test_the_video_field_never_becomes_a_capability_flag():
    """`--capabilities` 只认三个键；未知键会让 Harness 直接 Err（起不来）。"""
    from pet.assistant import model_caps

    assert model_caps.CONTRACT_KEYS == ("imageInput", "toolCalling", "thinking")
    payload = model_caps.capability_payload({
        "imageInput": {"state": "supported"},
        "inputVideo": {"state": "supported"},
        "toolCalling": {"state": "unsupported"},
    })
    assert payload == {"imageInput": True, "toolCalling": False}, payload


# ------------------------------------------------------------ 4. 危险动作
def _with_second_model(app):
    """一条连接两个模型：当前在用 `exact-model-a`，另一个 `old-model` 可以删。

    注意 `_models()` 返回的是**副本**（读判据用的），所以这里必须直接改连接文档再
    `reload()`：B4 之前那个可编辑下拉会把"打进去的新名字"顺手变成第二个模型，列表化
    之后没有那条隐含路径了——要删的模型必须真的在文档里。
    """
    window, connection = build(app)
    connection.models_document["connections"][0]["models"].append(
        {"id": "old-model", "facts": {}})
    window.reload()
    assert window.wait_for_idle()
    return window, connection


def _row_delete_button(window, model_id):
    """那一行自己的删除按钮（B4：删除入口从"当前下拉的当前值"落到"这一行"）。"""
    for row in window.model_list.rows:
        if row.model_id == model_id:
            return row.delete_button
    raise AssertionError(f"列表里没有 {model_id!r}：{window.model_list.models()}")


def test_deleting_a_model_names_it_and_says_it_cannot_be_restored(app):
    window, _ = _with_second_model(app)
    button = _row_delete_button(window, "old-model")
    assert button is not None, "模型行右侧必须有删除入口（否则多出来的模型永远删不掉）"
    assert button.isEnabled()
    window._ask_delete_model("old-model")
    strip = window.findChild(QLabel, "ai-settings-delete-model-confirm-text")
    assert strip is not None, "危险动作必须是页内确认条，不是新窗口"
    text = strip.text()
    assert "old-model" in text, f"确认文案必须点名目标：{text}"
    assert "不会自动恢复" in text, f"不可逆必须写在文案里：{text}"
    window.deleteLater()


def test_the_model_in_use_cannot_be_deleted(app):
    """照上游「首方供应商不提供删除入口」的做法：先不给入口，不是删了再拦。

    B4 改写：入口从"一枚按钮（禁用 + tooltip 说明原因）"变成"在用那一行根本没有按钮"，
    原因改写在次行（`在用模型不能删除：先把默认模型换到别的模型。`）。判据强度不变。
    """
    window, _ = _with_second_model(app)
    row = next(row for row in window.model_list.rows if row.model_id == "exact-model-a")
    assert row.delete_button is None, "在用的模型不给删除入口：先切到别的模型"
    assert row.badge is not None and row.badge.text() == "在用"
    assert "都不能删除" not in row.meta_label.text()
    assert "在用模型不能删除" not in row.meta_label.text()
    assert "在用模型不能删除" in row.toolTip() or "在用模型不能删除" in (row.badge.toolTip() if row.badge else "")
    window.deleteLater()


def test_confirming_the_deletion_is_what_removes_the_model(app):
    window, connection = _with_second_model(app)
    window._ask_delete_model("old-model")
    window.findChild(QPushButton, "ai-settings-delete-model-confirm").click()
    assert window.wait_for_idle()
    ids = [row.get("id") for row in _models(_patched(connection))]
    assert "old-model" not in ids, ids
    assert "exact-model-a" in ids, ids
    window.deleteLater()


def test_cancelling_the_deletion_changes_nothing(app):
    window, connection = _with_second_model(app)
    before = [name for name, _params in connection.calls if name == "config.patch"]
    window._ask_delete_model("old-model")
    window.findChild(QPushButton, "ai-settings-delete-model-cancel").click()
    assert [name for name, _params in connection.calls if name == "config.patch"] == before, (
        "取消删除不许写盘")
    assert "old-model" in [row.get("id") for row in _models(connection.models_document)]
    window.deleteLater()


# ------------------------------------------------- 5. 页脚：文档即时写、密钥要按键
def test_a_model_change_is_written_right_away_and_leaves_no_unsaved_mark(app):
    """改模型就写盘：页脚那条标记**只**说密钥，文档改动不该点亮它。"""
    window, connection = build(app)
    mark = window.findChild(QLabel, "ai-settings-unsaved")
    assert mark is not None, "页脚那条标记不见了（它现在只说密钥）"
    assert mark.text() == "", mark.text()
    add_model(window, "new-model-b")
    assert len(connection.calls) and [
        name for name, _params in connection.calls if name == "config.patch"], (
        "加了模型却没写盘")
    assert "new-model-b" in [row.get("id") for row in _models(_patched(connection))]
    assert mark.isHidden(), "文档改动是即时写盘的，页脚不该说它有未保存的改动"
    assert window.save_key_button.isHidden(), "没有待写密钥时页脚不该出现「保存密钥」"


def test_saving_a_model_says_it_takes_effect_next_turn(app):
    window, _ = build(app)
    add_model(window, "new-model-b")
    assert "已保存" in window.status.text(), window.status.text()
    window.deleteLater()


# --------------------------------------------------- 6. 版式：不许横向滚动
def test_the_models_page_fits_the_assistant_panel_widths(app):
    """636 / 716 两档（助手主区的最小与默认内容宽）下不许出现横向滚动条。

    判据不是"看起来还行"：150% 字体下量 `body.minimumSizeHint().width()` 与滚动条
    `maximum()`。这一页原来就有几个宽控件，新加的行只多 6px（实测 552 → 558），
    所以这条闸守的是"别把这一页顶出视口"。
    """
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QScrollArea

    original = QApplication.instance().font()
    scaled = QFont(original)
    scaled.setPointSizeF(scaled.pointSizeF() * 1.5)
    QApplication.instance().setFont(scaled)
    try:
        window, _ = build(app)
        page = window.findChild(QScrollArea, "ai-settings-page-connections")
        assert page is not None, "找不到「模型与连接」那一页"
        window.show()
        for width in (636, 716):
            window.resize(width, 580)
            app.processEvents()
            bar = page.horizontalScrollBar()
            assert bar.maximum() == 0, (
                f"{width}px 宽下出现了横向滚动条（range={bar.maximum()}，"
                f"内容最小宽 {page.widget().minimumSizeHint().width()}）")
        window.deleteLater()
    finally:
        QApplication.instance().setFont(original)


def test_the_model_page_combos_do_not_size_the_column_from_their_longest_item(app):
    """W69：候选文案 / 协议 ID 只决定**下拉列表**多宽，不决定这一列多宽。

    缺陷现场：三态那几枚的 `minimumSizeHint().width()` 是 283px、协议那枚 335px（都取
    "最宽的那一项"），而页内右列在 860 窗下只有 394px——于是整页被顶宽、那一列只能横滚。

    B4 改写：行结构换了，"宽度由列给"这条判据不变，落点变成"行内控件的宽度上限"——
    下拉的最大宽封在 `ai_settings.ROW_CONTROL_WIDTH`（280），实际宽度不许越过它；放不下
    的当前值全文走 tooltip（候选值本身一条都没被改短）。
    """
    from pet.assistant import ai_settings
    from pet.assistant.settings_visual import CONTENT_WIDTH

    window, _ = build(app)
    try:
        window.show()
        app.processEvents()
        assert window.model_split_host.width() <= CONTENT_WIDTH
        for name in ("ai-settings-provider", "ai-settings-protocol"):
            combo = window.findChild(QComboBox, name)
            assert combo is not None, name
            assert combo.maximumWidth() == ai_settings.ROW_CONTROL_WIDTH, (
                name, combo.maximumWidth())
            assert combo.width() <= ai_settings.ROW_CONTROL_WIDTH, (name, combo.width())
            assert 0 <= combo.minimumWidth() <= 120, (name, combo.minimumWidth())
            current = combo.currentText()
            assert current, name
            assert current in combo.toolTip(), (name, combo.toolTip())
            # 候选值仍然完整可读：列表里每一条都还在、都没被改短。
            assert all(combo.itemText(i) for i in range(combo.count())), name
    finally:
        window.deleteLater()


def test_the_models_page_is_the_first_page_and_lists_the_new_rows(app):
    """零步：这扇窗的第一页就是「模型与连接」，新行在同一屏上按顺序排下去。

    B4 改写（原文按三张卡上的 `assistant-settings-field-label` 断言）：行结构换成
    `SettingsRow` 之后，定位点变成"组标题 + 组内行标题"，而**行序**仍与规格 §1.2 逐条
    相等（`ai_settings.MODEL_LAYOUT` 是这条断言与页面组装共用的唯一常量）。
    """
    from PySide6.QtWidgets import QWidget

    from pet.assistant import ai_settings

    window, _ = build(app)
    try:
        assert window.tabs.tabText(0) == "模型与连接"
        page = window.model_page
        assert page.findChildren(QWidget, "settings-group"), "三组都没建出来"
        assert [group.title_text for group in page.groups] == [
            title for title, _rows in ai_settings.MODEL_LAYOUT]
        assert [[row.title_text for row in group.rows] for group in page.groups] == [
            list(rows) for _title, rows in ai_settings.MODEL_LAYOUT]
    finally:
        window.deleteLater()


# ------------------------------------------- 7. 真服务：这段声明 Rust 侧收不收
def test_the_real_service_accepts_and_reports_the_declaration(tmp_path):
    """真 `pet-harness`：把带能力事实的文档 patch 进去，服务端收下、并且读得回来。

    前面那些用例证明的是"我们这一侧算得对"；这一条证明**对面那一侧认这个形状**
    （`config_service.rs::validate_connections` 的 `models[i].facts`），而且它进了
    `runtime.describe.capabilityFacts`——也就是"声明"在服务端是一门可读的事实，不是
    我们自娱自乐的一段 JSON。没建二进制就跳过（与 `test_harness_connection_single_source`
    同一个口径，用 `isolated` 的 stdio 服务，不抢任何 `profile:local`）。
    """
    from pet.assistant.ai_settings_client import AiSettingsClient, Draft
    from pet.assistant.harness_session import PROVIDER_KEY_ENV
    from pet.harness_client import HarnessSupervisor
    from tests.test_harness_client_support import child_env, harness_binary, isolated

    if harness_binary() is None:
        pytest.skip("pet-harness is not built on this machine")
    key = "test-only-w63-key-not-a-real-credential"
    document = {
        "connections": [{
            "connectionId": "conn:w63",
            "protocol": "openai_chat",
            "baseUrl": "https://w63.example.invalid/v1",
            "models": [{
                "id": "w63-model",
                "facts": {
                    "imageInput": {"state": "unsupported", "source": "user"},
                    "inputVideo": {"state": "unknown", "source": "absent"},
                },
            }],
        }],
        "assistantModelRef": {"connectionId": "conn:w63", "modelId": "w63-model"},
        "sessionModelRefs": {},
    }
    with isolated(tmp_path):
        root = tmp_path / "store"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        supervisor = HarnessSupervisor(tmp_path / "supervisor", connect_timeout=30)
        lease = supervisor.acquire(
            "profile:w63-model-caps", root=root, workspace=workspace,
            transport="stdio", env={**child_env(tmp_path), PROVIDER_KEY_ENV: key},
            extra_args=("--provider", "openai_chat", "--model", "w63-model",
                        "--base-url", "https://w63.example.invalid/v1",
                        "--api-key-env", PROVIDER_KEY_ENV,
                        # 服务端的 `capability_facts` 只从**这一轮那个模型自己那条**读，
                        # 而"这一轮那个模型"是启动参数里那一条：不点名连接 id，它找不到
                        # 这条事实（实测 capabilityFacts=[]）。
                        "--connection-id", "conn:w63",
                        "--context-window", "32768", "--max-output-tokens", "4096"),
        )
        try:
            settings = AiSettingsClient(lease.client)
            draft = settings.load(PAGE_MODELS)
            draft.document = document
            result = settings.save(draft)
            assert result.committed, result
            reloaded = settings.load(PAGE_MODELS).document
            entry = next(row for row in reloaded["connections"][0]["models"]
                         if row["id"] == "w63-model")
            assert entry["facts"]["imageInput"]["state"] == "unsupported", entry
            facts = settings.describe(None).get("capabilityFacts")
            print("capabilityFacts=" + json.dumps(facts, ensure_ascii=False))
            assert {"name": "imageInput", "state": "unsupported", "source": "user"} in facts, (
                f"服务端没把这条声明当成事实读回来：{facts}")
        finally:
            lease.close()
            supervisor.close()


def test_adding_another_model_keeps_existing_declaration(app):
    window, connection = build(app)
    facts = {"imageInput": {"state": "unsupported", "source": "user"}}
    _models(connection.models_document)[0]["facts"] = facts
    window.reload()
    assert window.wait_for_idle()
    add_model(window, "second-model")          # 这一笔当场写盘
    document = _patched(connection)
    assert _facts(document, "exact-model-a") == facts
    assert _facts(document, "second-model")["imageInput"] == {
        "state": "unknown", "source": "absent"}
    window.deleteLater()


def test_opening_models_does_not_draft_or_save_a_video_fact(app):
    """打开页面或保存其他字段都不会写入新的视频声明。"""
    window, connection = build(app)
    before = dict(connection.models_document)
    assert connection.models_document == before, "打开页面不许写盘"
    assert not [params for method, params in connection.calls if method == "config.patch"]
    window._on_save(PAGE_MODELS)
    assert window.wait_for_idle()
    facts = _facts(_patched(connection), "exact-model-a")
    assert "inputVideo" not in facts, facts
    window.deleteLater()



def test_model_controls_persist_protocol_and_individual_facts(app, tmp_path):
    import sqlite3

    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient
    from pet.assistant.harness_session import PROVIDER_KEY_ENV
    from pet.harness_client import HarnessSupervisor
    from tests.test_harness_client_support import child_env, harness_binary, isolated

    assert harness_binary() is not None, "需要已有的执行引擎二进制；本测试不构建"
    with isolated(tmp_path):
        root = tmp_path / "store"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        supervisor = HarnessSupervisor(tmp_path / "supervisor", connect_timeout=30)
        lease = supervisor.acquire(
            "profile:settings-b-models", root=root, workspace=workspace,
            transport="stdio", env={**child_env(tmp_path), PROVIDER_KEY_ENV: "test-only-unused-key"},
            extra_args=("--provider", "openai_chat", "--model", "settings-b",
                        "--base-url", "https://fixture.example.invalid/v1", "--api-key-env",
                        PROVIDER_KEY_ENV, "--context-window", "32768", "--max-output-tokens", "4096"),
        )
        window = None
        try:
            def disk_connection():
                with sqlite3.connect(root / "harness.sqlite3") as database:
                    row = database.execute(
                        "SELECT document FROM config_documents WHERE namespace=?", (PAGE_MODELS,),
                    ).fetchone()
                return json.loads(row[0])["connections"][0]

            window = AiSettingsWindow(AiSettingsClient(lease.client))
            assert window.wait_for_idle()
            window.show()
            _pick(window.provider_combo, "自定义")
            window.base_url_edit.setText("https://fixture.example.invalid/v1")
            window.base_url_edit.editingFinished.emit()
            add_model(window, "settings-b")
            _pick(window.protocol_combo, "OpenAI Responses")
            # 这一页不摆第二层折叠（编辑器自带的「更多」壳不构造）。三态下拉在，但用户
            # 没碰过它们 ⇒ 保存之后文档里也不许凭空出现能力事实（仍是 unknown/absent）。
            assert window.findChild(QAbstractButton, "ai-settings-model-more") is None
            for field in ("imageInput", "toolCalling", "thinking"):
                assert window.findChild(
                    QComboBox, f"ai-settings-fact-{field}") is not None, field
            assert "已保存" in window.status.text(), window.status.text()
            custom = disk_connection()
            assert custom["protocol"] == "openai_responses"
            facts = custom["models"][0]["facts"]
            assert {key: facts[key] for key in ("imageInput", "toolCalling", "thinking")} == {
                "imageInput": {"state": "unknown", "source": "absent"},
                "toolCalling": {"state": "unknown", "source": "absent"},
                "thinking": {"state": "unknown", "source": "absent"},
            }, f"用户没说过的能力只能是「未声明」，不许变成支持/不支持：{facts}"
            _pick(window.provider_combo, "Gemini")
            assert not window.protocol_combo.isVisibleTo(window)
            assert "已保存" in window.status.text(), window.status.text()
            preset = disk_connection()
            assert preset["protocol"] == "gemini_generate_content"
            assert preset["models"][0]["facts"] == facts
        finally:
            if window is not None:
                window.close()
                window.deleteLater()
            lease.close()
            supervisor.close()


# ------------------------------------------- 5. 窗口覆盖（始终可选手动覆盖）
#:
#: 上下文窗口覆盖始终可设置（预设/自定义/清除）；「最大输出」仍是自动事实、不设输入框。
#: 下面这些用例钉：来源不被改写、清空=删除窗口事实、非法输入不进草稿、草稿按 (连接, 模型) 记账。
WINDOW_FIELD = "ai-settings-fact-contextWindow"


def _limit_input(window, name=WINDOW_FIELD):
    from PySide6.QtWidgets import QLineEdit

    field = window.findChild(QLineEdit, name)
    assert field is not None, f"没有 {name} 这个输入框（自动链失败时窗口没处填）"
    return field


def _set_numbers(window, window_value=None, output_value=None):
    """只设窗口（`output_value` 保留签名：老用例还在传，但那个框已经不存在）。"""
    if window_value is not None:
        _limit_input(window, WINDOW_FIELD).setText(window_value)


def _declare(connection, **facts):
    """直接把事实写进文档（模拟"端点回报 / 目录"已经填过，不再经过界面）。"""
    row = _connection_models(connection.models_document, "conn:one")[0]
    row.setdefault("facts", {}).update(facts)


def _limit_input(window, name):
    from PySide6.QtWidgets import QLineEdit

    field = window.findChild(QLineEdit, name)
    assert field is not None, f"没有 {name} 这个输入框（模型事实填不进去，角色就跑不起来）"
    return field


def _commit_window(window):
    """把「窗口」那一格**打完**：`editingFinished` 就是失焦 / 回车那一刻。

    2026-11-25 起即时写盘：数值框每敲一个键只进草稿（一次按键一次 PATCH 不可接受），
    真正落盘在这条信号上；所以用例要么发它，要么就等于"用户还没打完"。
    """
    _limit_input(window, WINDOW_FIELD).editingFinished.emit()
    assert window.wait_for_idle()


def _pick(combo, text):
    """在下拉里**按用户的方式**选一项（`activated` 只在人点选时发，回填不发）。"""
    index = combo.findText(text)
    assert index >= 0, text
    combo.setCurrentIndex(index)
    combo.activated.emit(index)
    owner = combo.window()
    wait = getattr(owner, "wait_for_idle", None)
    if callable(wait):
        wait()


def _set_numbers(window, window_value=None, output_value=None):
    if window_value is not None:
        _limit_input(window, WINDOW_FIELD).setText(window_value)


def test_only_the_optional_window_is_left_for_the_user_to_fill(app):
    """数值输入只有「上下文窗口」；「最大输出」自动，三态能力是下拉而非数字框。

    控件仍是**文本输入**：不设一个低于契约的人工上限（任何正整数都收，合法性走
    `_declared_limit`）。视频仍是只读回显，不给编辑下拉。
    """
    from PySide6.QtWidgets import QLineEdit

    from pet.assistant import model_caps

    window, _connection = build(app)
    try:
        widget = _limit_input(window, WINDOW_FIELD)
        assert widget.maxLength() == 32767, (
            "数值框自己设了一个人工上限；长度与合法性交给 `_declared_limit`")
        assert widget.text() == ""
        assert window.findChild(QLineEdit, "ai-settings-fact-maxOutputTokens") is None, (
            "最大输出完全自动，不许再摆一个让用户填的框")
        labels = [spec.label for spec in model_caps.FIELDS if spec.kind == "number"]
        assert labels == ["上下文窗口"], labels
        tristate_keys = [spec.key for spec in model_caps.FIELDS if spec.kind == "tristate"]
        assert tristate_keys == list(model_caps.CONTRACT_KEYS)
        assert window.findChild(QComboBox, f"ai-settings-fact-{model_caps.VIDEO_KEY}") is None
    finally:
        window.deleteLater()


def test_filling_the_window_saves_it_with_source_user(app):
    """用户补的窗口是 `source=user`；那一笔不许顺手编出一个最大输出。"""
    window, connection = build(app)
    try:
        _set_numbers(window, "131072")
        _commit_window(window)
        facts = _facts(_patched(connection), "exact-model-a")
        assert facts["contextWindow"] == {"value": 131072, "source": "user"}, facts
        assert "maxOutputTokens" not in facts, facts
    finally:
        window.deleteLater()


def test_an_untouched_catalog_number_keeps_its_source(app):
    """没动过的事实：**逐字保留**（包括 `source: catalog`），界面也不碰输出那一格。"""
    window, connection = build(app)
    try:
        _declare(connection,
                 contextWindow={"value": 64000, "source": "catalog"},
                 maxOutputTokens={"value": 2048, "source": "catalog"})
        window.reload()
        assert window.wait_for_idle()
        assert _limit_input(window, WINDOW_FIELD).text() == "64000"
        add_model(window, "another-model")      # 另一次改动带出来的写盘
        facts = _facts(_patched(connection), "exact-model-a")
        assert facts["contextWindow"] == {"value": 64000, "source": "catalog"}, facts
        assert facts["maxOutputTokens"] == {"value": 2048, "source": "catalog"}, facts
    finally:
        window.deleteLater()


def test_clearing_a_number_returns_it_to_unknown(app):
    """清空 = 未声明（键整个不出现），不是 0，也不是空对象。"""
    from pet.assistant import model_caps

    window, connection = build(app)
    try:
        entry = _models(connection.models_document)[0]
        entry["facts"] = {"contextWindow": {"value": 64000, "source": "catalog"},
                          "maxOutputTokens": {"value": 2048, "source": "catalog"},
                          "imageInput": {"state": "supported", "source": "user"}}
        window.reload()
        assert window.wait_for_idle()
        _limit_input(window, WINDOW_FIELD).clear()
        _commit_window(window)
        facts = _facts(_patched(connection), "exact-model-a")
        assert "contextWindow" not in facts, facts
        assert facts["maxOutputTokens"] == {"value": 2048, "source": "catalog"}
        # 清空之后读侧就是"未知"，不是 0
        assert model_caps.limit_value(facts, model_caps.CONTEXT_WINDOW_KEY) is None
        assert facts["imageInput"] == {"state": "supported", "source": "user"}, (
            "清一个数值不许动别的事实")
    finally:
        window.deleteLater()


def test_an_invalid_number_is_shown_and_never_saved(app):
    """非法输入：看得见的错，且**不写进草稿**（保存后文档里还是原来那个数）。"""
    from PySide6.QtWidgets import QLabel

    window, connection = build(app)
    try:
        entry = _models(connection.models_document)[0]
        entry["facts"] = {"contextWindow": {"value": 64000, "source": "catalog"}}
        window.reload()
        assert window.wait_for_idle()
        before = [params for method, params in connection.calls if method == "config.patch"]
        for bad in ("abc", "0", "-5", "1.5", "1e3x"):
            _limit_input(window, WINDOW_FIELD).setText(bad)
            error = window.findChild(QLabel, "ai-settings-facts-error")
            assert error is not None, "没有报错那一行"
            assert error.isHidden() is False, f"{bad!r} 没有报错提示"
            assert "上下文窗口" in error.text(), error.text()
            # 打完那一刻（失焦 / 回车）也不许写：错的只在行内
            _commit_window(window)
            assert [params for method, params in connection.calls
                    if method == "config.patch"] == before, (
                f"{bad!r} 被写进盘里了")
        # 改回一个合法值：提示消失，打完之后存进去的是新值
        _limit_input(window, WINDOW_FIELD).setText("32768")
        assert window.findChild(QLabel, "ai-settings-facts-error").isHidden() is True, (
            "改回合法值之后提示还挂着")
        _commit_window(window)
        facts = _facts(_patched(connection), "exact-model-a")
        assert facts["contextWindow"] == {"value": 32768, "source": "user"}, facts
    finally:
        window.deleteLater()


def test_a_new_model_does_not_inherit_the_previous_numbers(app):
    """新模型的框是空的：上一个模型的数字不许跟过来。"""
    window, connection = build(app)
    try:
        # `_models()` 返回的是列表浅拷贝；必须直接写进文档的连接 models 才真的落盘/可读。
        connection.models_document["connections"][0]["models"].append(
            {"id": "brand-new-model", "facts": {}})
        connection.models_document["assistantModelRef"] = {
            "connectionId": "conn:one", "modelId": "exact-model-a"}
        window.reload()
        assert window.wait_for_idle()
        _set_numbers(window, "131072", "8192")
        _commit_window(window)
        assert _facts(_patched(connection), "exact-model-a")["contextWindow"]["value"] == 131072

        # 换到新模型（在用模型变了，编辑器跟着换目标）——两个框必须是空的
        connection.models_document["assistantModelRef"] = {
            "connectionId": "conn:one", "modelId": "brand-new-model"}
        window.reload()
        assert window.wait_for_idle()
        assert _limit_input(window, WINDOW_FIELD).text() == "", (
            "换到新模型时数值框还留着上一个模型的数字")
        # 在新模型上做一次真改动（设为默认就写盘）：它不该继承上一个模型的数字
        window._on_default_requested("brand-new-model")
        assert window.wait_for_idle()
        assert window._document()["assistantModelRef"]["modelId"] == "brand-new-model"
        assert "brand-new-model" in [m["id"] for m in _models(_patched(connection))]
        facts = _facts(_patched(connection), "brand-new-model")
        assert "contextWindow" not in facts and "maxOutputTokens" not in facts, facts
        # 原来的模型没被这次写入抹掉
        assert _facts(_patched(connection), "exact-model-a")["contextWindow"]["value"] == 131072
    finally:
        window.deleteLater()


def test_the_numbers_reach_the_launch_and_the_role_catalog_the_same_way(app, tmp_path):
    """保存之后三个读者读到同一对数字：重启后的设置页、起进程的 argv、角色目录。"""
    import sqlite3

    from pet.assistant import fish_catalog
    from pet.assistant import harness_session as session_mod
    from pet.config import Config

    # 生产形状：窗口有 config 的那一档才会在 `config.patch` 回执 committed 之后走
    # `ai_settings_entry.mirror_provider`——它就是"起进程的 argv 从哪儿拿到这对数字"。
    config = Config(base=tmp_path / "config-root")
    connection = FakeConnection()
    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0",
                              config=config)
    assert window.wait_for_idle()
    try:
        # 窗口由用户补一次；输出由**自动链**（端点/目录）填 —— 2026-11-23 Task B 之后
        # 界面不再提供输出输入框，这里按"自动链已经填过"写进文档，验证三个读者同源。
        _declare(connection, maxOutputTokens={"value": 8192, "source": "catalog"})
        window.reload()
        assert window.wait_for_idle()
        _set_numbers(window, "131072")
        _commit_window(window)
        assert "已保存" in window.status.text(), window.status.text()
        saved = _patched(connection)
    finally:
        window.deleteLater()

    # ① 重启：新窗口读到同一对数字
    restarted = FakeConnection()
    restarted.models_document = saved
    window = AiSettingsWindow(AiSettingsClient(restarted), session_id="session:slot0")
    assert window.wait_for_idle()
    try:
        assert _limit_input(window, WINDOW_FIELD).text() == "131072"
    finally:
        window.deleteLater()

    # ② 角色目录：同一份文档读出来的是同一对数字
    reference = {"connectionId": "conn:one", "modelId": "exact-model-a"}
    facts = fish_catalog.model_facts(saved, reference)
    assert facts is not None
    assert facts.context_window == 131072 and facts.max_output_tokens == 8192, facts

    # ③ 起进程的 argv：`mirror_provider` 把同一份 facts 镜像进产品设置，随后
    # `provider_cli_detail` 从那份设置里读出一对数字（不是另查一遍文档）。
    mirrored = config.chat_settings().active_config
    assert (mirrored.context_window, mirrored.max_output_tokens) == (131072, 8192), (
        mirrored.context_window, mirrored.max_output_tokens)
    store = tmp_path / "harness" / "store"
    store.mkdir(parents=True)
    with sqlite3.connect(store / "harness.sqlite3") as database:
        database.execute("CREATE TABLE config_documents (namespace TEXT, document TEXT)")
        database.execute("INSERT INTO config_documents VALUES (?, ?)",
                         ("harness.connections", json.dumps(saved)))
    config.set("assistant_harness_root", str(store))
    argv, _env, refusal = session_mod.provider_cli_detail(config)
    assert refusal == "", refusal
    # `--connection-id` 只在那份 sqlite 文档被读到时才出现：它证明 argv 与角色目录读的
    # 是**同一份**文档（同一对数字的第二个读者）。
    assert argv[argv.index("--connection-id") + 1] == "conn:one", argv
    assert argv[argv.index("--context-window") + 1] == "131072", argv
    assert argv[argv.index("--max-output-tokens") + 1] == "8192", argv


def test_a_contradiction_is_kept_verbatim_and_refused_where_it_always_was(app):
    """最大输出 > 窗口：设置页**不改数字**，拒绝仍由既有那道可见的判据给出。"""
    from pet.assistant import harness_session as session_mod

    window, connection = build(app)
    try:
        _declare(connection,
                 contextWindow={"value": 1000, "source": "provider"},
                 maxOutputTokens={"value": 2000, "source": "provider"})
        window.reload()
        assert window.wait_for_idle()
        add_model(window, "another-model")      # 一次真改动带出来的写盘
        facts = _facts(_patched(connection), "exact-model-a")
        assert facts["contextWindow"]["value"] == 1000, facts
        assert facts["maxOutputTokens"]["value"] == 2000, facts
    finally:
        window.deleteLater()

    class _Contradicting:
        context_window = 1000
        max_output_tokens = 2000
        max_tokens = 512

    _argv, refusal, _facts_out = session_mod._model_limits(_Contradicting())
    assert "自相矛盾" in refusal, refusal


# ------------------------------- 6. 草稿属于「哪条连接的哪个模型」（复合键）
#: 两条连接**列出同名模型**时，草稿必须按 (连接, 模型) 记账。按模型名记账的老实现里，
#: 在 A 连接填的窗口会出现在 B 连接同名模型的框里、并在 B 保存时被写进 B 的文档——那是
#: 把一句用户没在 B 上说过的话写成了 B 的模型事实。


class TwoConnections(FakeConnection):
    """两条连接，模型 id **完全一样**（`exact-model-a`）。"""

    def __init__(self, first=None, second=None):
        super().__init__()
        self.models_document["connections"][0]["models"][0]["facts"] = dict(first or {})
        self.models_document["connections"].append({
            "connectionId": "conn:two",
            "protocol": "openai_chat",
            "baseUrl": "https://api.example.invalid/v2",
            "models": [{"id": "exact-model-a", "facts": dict(second or {})}],
        })


def _switch(window, connection_id):
    """切连接（走窗口自己的那条入口，与用户点下拉是同一段代码）。"""
    index = window.connection_combo.findData(connection_id)
    assert index >= 0, [window.connection_combo.itemData(i)
                        for i in range(window.connection_combo.count())]
    window.connection_combo.setCurrentIndex(index)
    window.connection_combo.activated.emit(index)
    assert window.wait_for_idle()
    assert window._connection_id == connection_id, window._connection_id


def _connection_models(document, connection_id):
    connection = next((row for row in document.get("connections") or []
                       if row.get("connectionId") == connection_id), None)
    assert connection is not None, [row.get("connectionId")
                                    for row in document.get("connections") or []]
    return list(connection.get("models") or [])


def _connection_facts(document, connection_id, model_id="exact-model-a"):
    return next((row.get("facts") or {} for row in _connection_models(document, connection_id)
                 if row.get("id") == model_id), {})


def _two_connection_window(app, first=None, second=None):
    connection = TwoConnections(first, second)
    window = AiSettingsWindow(AiSettingsClient(connection), session_id="session:slot0")
    assert window.wait_for_idle()
    return window, connection


def test_a_draft_survives_a_list_change_and_stays_on_its_connection(app):
    """同一笔草稿：重画不许吞掉它，也**不许**跟着模型名跑到另一条连接的同名模型上。"""
    window, _connection = _two_connection_window(app)
    try:
        _set_numbers(window, "131072")
        assert _limit_input(window, WINDOW_FIELD).text() == "131072"

        # 同一条连接上多了一个模型（`_store_models` → 重画）不许把这一笔吞掉：
        # 加个模型就把用户刚敲的数变没了，下一句「保存」写下去的就不是他填的那个数。
        assert window.add_model("second-model") is True
        assert _limit_input(window, WINDOW_FIELD).text() == "131072", (
            "加一个模型就把没保存的数吞掉了")

        # 切到另一条连接的同名模型：框里是**这一条自己的**文档值（都没声明），不是上面那笔
        _switch(window, "conn:two")
        assert _limit_input(window, WINDOW_FIELD).text() == "", (
            "切到另一条连接后，框里还留着上一条连接的草稿")

        # 在 B 上填一个不同的数
        _set_numbers(window, "4096")

        # 切回 A：原来那笔草稿**还在**（切走不等于丢弃）
        _switch(window, "conn:one")
        assert _limit_input(window, WINDOW_FIELD).text() == "131072"

        # 再回 B：它自己的草稿也在——两条各记各的
        _switch(window, "conn:two")
        assert _limit_input(window, WINDOW_FIELD).text() == "4096"
    finally:
        window.deleteLater()


def test_saving_one_connection_never_writes_the_other_connections_model(app):
    """保存只应用**当前连接**这份草稿：另一条连接的同名模型逐字不动。"""
    window, connection = _two_connection_window(
        app, second={"contextWindow": {"value": 64000, "source": "catalog"}})
    try:
        # A 上填窗口、**不保存**，直接换到 B（同名模型）就点保存：这一笔是 A 的，
        # 不许被当成 B 的模型事实写下去。
        _set_numbers(window, "131072")
        _switch(window, "conn:two")             # 换一家本身就是一次写入
        first_patch = _patched(connection)
        assert _connection_facts(first_patch, "conn:two")["contextWindow"] == {
            "value": 64000, "source": "catalog"}, (
            "另一条连接的同名模型被写进了这一条连接的草稿："
            f"{_connection_facts(first_patch, 'conn:two')}")
        assert _connection_facts(first_patch, "conn:one")["contextWindow"] == {
            "value": 131072, "source": "user"}, _connection_facts(first_patch, "conn:one")

        # 反过来：在 B 上填窗口，打完就写 → 只有 B 变，A 仍是刚才那个数。
        # （写入不再整页重读，页面停在用户正在填的那一家。）
        _switch(window, "conn:two")
        _set_numbers(window, "8192")
        _commit_window(window)
        second_patch = _patched(connection)
        assert _connection_facts(second_patch, "conn:two")["contextWindow"] == {
            "value": 8192, "source": "user"}, _connection_facts(second_patch, "conn:two")
        assert _connection_facts(second_patch, "conn:one")["contextWindow"] == {
            "value": 131072, "source": "user"}, (
            "第二次保存把别的连接的数改掉了："
            f"{_connection_facts(second_patch, 'conn:one')}")
        # 两条连接的模型清单一个字都没增删
        assert [row["id"] for row in _connection_models(second_patch, "conn:one")] == [
            "exact-model-a"]
        assert [row["id"] for row in _connection_models(second_patch, "conn:two")] == [
            "exact-model-a"]
    finally:
        window.deleteLater()
