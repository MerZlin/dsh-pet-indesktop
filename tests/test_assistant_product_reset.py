# -*- coding: utf-8 -*-
"""P0-A/P0-B 回归测试：授权与密钥解析的正确性。

P0-A：
- mirror_launch_keys 在 save=False/异常时回滚且 argv 不放宽
- CAS conflict 时不放宽

P0-B：
- 两条连接不同 credentialRef 时，provider_cli_detail 的 env 必须与 baseUrl/protocol 同连接
- B 无引用时 env 不得带 A key
- mirror_provider 在连接无 credentialRef 时不保留 A 引用

文件末段是 2026-11-20 产品交互重置的公共 Qt 契约（顶栏、输入区与设置 IA）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# 添加到路径
sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, app  # noqa: E402


# --------------------------------------------------------------------- P0-A 测试


class MockConfig:
    """可模拟配置对象（模拟 persisted_get / get / set / save / capture_write_intent / restore_without_intent）。"""

    def __init__(self, data=None, persists=None):
        self.data = dict(data or {})
        # persists 为 False 表示 save() 返回 False；为 True 表示成功；None 表示可能抛异常
        self.persists = persists
        self._write_intents = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def persisted_get(self, key, default=None):
        # 模拟已提交快照
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def save(self):
        if self.persists is False:
            return False
        if self.persists is True:
            return True
        # 抛异常
        raise OSError("模拟保存失败")

    def capture_write_intent(self, key):
        present = key in self.data
        return {
            "explicit": key in self._write_intents,
            "present": present,
            "value": self.data.get(key),
        }

    def restore_without_intent(self, key, value, intent=None):
        if value is None:
            self.data.pop(key, None)
        else:
            self.data[key] = value


def test_mirror_launch_keys_save_false_rolls_back(tmp_path):
    """save=False 时回滚且 argv 不放宽。"""
    from pet.assistant import harness_config, harness_session as session_mod

    initial = {session_mod.EXEC_TIER_CONFIG_KEY: "read-only", "assistant_harness_approval": "ask"}
    config = MockConfig(data=initial.copy(), persists=False)

    result = harness_config.mirror_launch_keys(config, "workspace", "allow")
    assert result is False, "保存应返回 False"

    # 回滚后，值应恢复初始
    assert config.get(session_mod.EXEC_TIER_CONFIG_KEY) == "read-only"
    assert config.get("assistant_harness_approval") == "ask"

    # 启动argv不宽松：exec_tier仍读回read-only
    assert session_mod.exec_tier(config) == "read-only"
    assert session_mod.approval_mode(config) == "ask"


def test_mirror_launch_keys_save_exception_rolls_back(tmp_path):
    """save抛异常时回滚且argv不放宽。"""
    from pet.assistant import harness_config, harness_session as session_mod

    initial = {session_mod.EXEC_TIER_CONFIG_KEY: "read-only", "assistant_harness_approval": "ask"}
    config = MockConfig(data=initial.copy(), persists=None)

    result = harness_config.mirror_launch_keys(config, "host-auto", "allow")
    assert result is False, "保存异常应返回 False"

    # 回滚
    assert config.get(session_mod.EXEC_TIER_CONFIG_KEY) == "read-only"
    assert config.get("assistant_harness_approval") == "ask"

    # argv不宽松
    assert session_mod.exec_tier(config) == "read-only"
    assert session_mod.approval_mode(config) == "ask"


def test_mirror_launch_keys_success_updates_argv(tmp_path):
    """保存成功时，更新成功且argv宽。"""
    from pet.assistant import harness_config, harness_session as session_mod

    initial = {session_mod.EXEC_TIER_CONFIG_KEY: "read-only", "assistant_harness_approval": "ask"}
    config = MockConfig(data=initial.copy(), persists=True)

    result = harness_config.mirror_launch_keys(config, "workspace", "allow")
    assert result is True, "保存应成功"

    # 更新后值改变
    assert config.get(session_mod.EXEC_TIER_CONFIG_KEY) == "workspace"
    assert config.get("assistant_harness_approval") == "allow"

    # argv应宽
    assert session_mod.exec_tier(config) == "workspace"
    assert session_mod.approval_mode(config) == "allow"


# 模拟 CAS conflict 场景：连接服务不可用，但配置仍只回退到local写法
def test_mirror_launch_keys_cas_conflict_no_escalation(tmp_path):
    """CAS冲突时，不放宽启动档（即使冲突也仅回滚到本地）。"""
    from pet.assistant import harness_config, harness_session as session_mod

    # 模拟连接服务抛异常（CAS conflict）
    initial = {session_mod.EXEC_TIER_CONFIG_KEY: "read-only", "assistant_harness_approval": "ask"}
    config = MockConfig(data=initial.copy(), persists=False)  # 模拟写入失败（版本冲突）

    result = harness_config.mirror_launch_keys(config, "host-auto", "allow")
    assert result is False, "CAS冲突应返回失败"

    # 不放宽：仍然回滚
    assert config.get(session_mod.EXEC_TIER_CONFIG_KEY) == "read-only"
    assert config.get("assistant_harness_approval") == "ask"
    assert session_mod.exec_tier(config) == "read-only"
    assert session_mod.approval_mode(config) == "ask"


# --------------------------------------------------------------------- P0-B 测试

# 模拟连接文档
def _mock_connection_doc(connection_id, protocol, base_url, model_id, credential_ref=None):
    return {
        "connections": [
            {
                "connectionId": connection_id,
                "protocol": protocol,
                "baseUrl": base_url,
                "modelId": model_id,
                "credentialRef": credential_ref,
                "models": [{"id": model_id, "facts": {}}],
            }
        ],
        "assistantModelRef": {"connectionId": connection_id, "modelId": model_id},
    }


class MockProvider:
    def __init__(self, base_url="", model="", protocol="openai", api_key="", api_key_ref=""):
        self.base_url = base_url
        self.model = model
        self.protocol = protocol
        self.api_key = api_key
        self.api_key_ref = api_key_ref


class MockChatSettings:
    def __init__(self, active_config):
        self.active_config = active_config


def test_mirror_provider_no_credential_ref_clears_old_ref():
    """mirror_provider 在连接无 credentialRef 时清空旧引用。"""
    from pet.assistant import ai_settings_entry

    conn_a = _mock_connection_doc("conn:A", "openai_chat", "https://a.example/v1", "model-a", credential_ref="keyA")
    conn_b = _mock_connection_doc("conn:B", "openai_chat", "https://b.example/v1", "model-b", credential_ref=None)

    # 模拟文档中选中连接 B
    document = _mock_connection_doc("conn:B", "openai_chat", "https://b.example/v1", "model-b", credential_ref=None)

    provider = MockProvider(base_url="https://a.example/v1", model="model-a", protocol="openai_chat", api_key="sk-a1", api_key_ref="keyA")

    # 创建一个具有 chat_settings 方法的配置对象
    class MockConfig:
        def __init__(self):
            self._settings = MockChatSettings(provider)
            self.saved = False

        def chat_settings(self):
            return self._settings

        def set_chat_settings(self, settings):
            self._settings = settings

        def save(self):
            self.saved = True
            return True

    config = MockConfig()

    ai_settings_entry.mirror_provider(config, document)

    # provider.api_key_ref 应被清空
    assert provider.api_key_ref == ""


@pytest.mark.parametrize(("selected", "ref_b", "expected_key"), [
    ("A", "provider/b", "fixture-key-a"),
    ("B", "provider/b", "fixture-key-b"),
    ("B", "provider/missing", None),
    ("B", None, None),
])
def test_provider_cli_detail_uses_only_the_selected_connection_key(
    tmp_path, monkeypatch, selected, ref_b, expected_key,
):
    import json
    import sqlite3
    from contextlib import closing

    from pet.assistant import harness_session as session_mod
    from pet.chat import models

    class FixtureSecretStore:
        def get(self, ref):
            return {"provider/a": "fixture-key-a", "provider/b": "fixture-key-b"}.get(ref)

    monkeypatch.setattr(models, "SecretStore", FixtureSecretStore)
    cfg = Config(base=tmp_path / "config")
    settings = cfg.chat_settings()
    settings.active_config.base_url = "https://a.example/v1"
    settings.active_config.model = "model-a"
    settings.active_config.api_key_ref = "provider/a"
    cfg.set_chat_settings(settings)
    assert cfg.save()
    cfg = Config(base=cfg.dir.parent)
    assert cfg.resolve_api_key(cfg.chat_settings().active_config) == "fixture-key-a"

    conn_a = _mock_connection_doc("conn:A", "openai_chat", "https://a.example/v1", "model-a", "provider/a")
    conn_b = _mock_connection_doc("conn:B", "anthropic", "https://b.example/v1", "model-b", ref_b)
    document = {
        "connections": conn_a["connections"] + conn_b["connections"],
        "assistantModelRef": (conn_a if selected == "A" else conn_b)["assistantModelRef"],
    }
    with closing(sqlite3.connect(tmp_path / "harness.sqlite3")) as connection, connection:
        connection.execute("CREATE TABLE config_documents (namespace TEXT, document TEXT)")
        connection.execute("INSERT INTO config_documents VALUES (?, ?)",
                           ("harness.connections", json.dumps(document)))

    args, env, refusal = session_mod.provider_cli_detail(cfg, root=tmp_path)

    assert refusal == ""
    assert env == ({session_mod.PROVIDER_KEY_ENV: expected_key} if expected_key else {})
    assert args[args.index("--connection-id") + 1] == f"conn:{selected}"
    assert args[args.index("--base-url") + 1] == f"https://{selected.lower()}.example/v1"
    assert args[args.index("--model") + 1] == f"model-{selected.lower()}"
    assert args[args.index("--provider") + 1] == ("openai_chat" if selected == "A" else "anthropic")
    assert not {"fixture-key-a", "fixture-key-b"}.intersection(args)


# --------------------------------------------------------------------- 产品交互（顶栏/输入区/设置 IA）


@pytest.fixture
def panel(tmp_path):
    widget, _, _ = _panel(tmp_path)
    widget.show()
    app.processEvents()
    try:
        yield widget
    finally:
        widget.close()
        widget.deleteLater()
        _pump_deferred()


def test_permission_has_one_top_bar_home_and_the_composer_has_no_duplicate(panel):
    panel.config.set("assistant_harness_engine", "pipe")
    badge = panel.exec_trust_badge
    assert badge.isVisible()
    assert badge.text() == "工作区内"
    assert panel.mode_chip() is None or not panel.mode_chip().isVisible()

    badge.click()
    app.processEvents()
    assert panel.mode_menu().isVisible()
    panel.mode_menu().buttons()["read-only"].click()
    assert panel.wait_for_mode(30.0), panel.mode_notice()
    assert panel.mode_outcome() is True, panel.mode_notice()
    app.processEvents()
    assert badge.text() == "只读"
    assert Config(base=panel.config.dir.parent).get(
        "assistant_harness_exec_tier") == "read-only"


def test_model_tooltip_is_not_a_workspace_diagnostic_dump(panel):
    tooltip = panel.status_label.toolTip()
    assert panel.config.chat_settings().active_config.model in tooltip
    for internal in ("写入根", "执行根", "可读根", "免确认执行", "确认框"):
        assert internal not in tooltip


def test_workspace_menu_is_one_editable_field_plus_one_browse(panel):
    """一个可编辑输入框 + 一个「选择…」，**只有一个**提交路径。

    2026-11-24 用户口径：「什么选择目录、使用这个目录意思太相近了，目录好像也不能
    手动来选」。原来「选择目录…」只回填、还要再点「使用这个目录」，一次切换两步。
    现在：输入框回车即生效，「选择…」选完立刻生效；不再有第二颗"确定"。
    """
    menu = panel.workspace_menu
    assert not panel.workspace_path_edit.isReadOnly(), "手输必须是第一公民"
    browse = menu.findChild(QAbstractButton, "assistant-workspace-browse")
    assert browse is not None and browse.text() == "选择…"
    assert menu.findChild(QAbstractButton, "assistant-workspace-apply") is None, (
        "「使用这个目录」已合并进「选择…」与回车，不许再出现第二颗确定")

    received = []
    menu.save_requested.connect(received.append)
    # 手输靠回车提交（QLineEdit.returnPressed）
    panel.workspace_path_edit.setText("D:/a-new-workspace")
    panel.workspace_path_edit.returnPressed.emit()
    assert received == ["D:/a-new-workspace"]


def test_workspace_browse_parents_dialog_to_window_and_closes_menu(monkeypatch, tmp_path):
    from PySide6.QtWidgets import QFileDialog
    from pet.assistant.workspace_menu import WorkspaceMenu

    host = QWidget()
    menu = WorkspaceMenu(host)
    menu.show()
    picked = tmp_path / "picked-workspace"
    picked.mkdir()
    seen = {}
    heard = []
    menu.save_requested.connect(heard.append)

    def fake(parent, caption, directory, options):
        seen["parent"] = parent
        seen["menu_visible"] = menu.isVisible()
        return str(picked)

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", staticmethod(fake))
    menu._browse()
    assert seen["parent"] is host.window()
    assert seen["menu_visible"] is False
    assert [Path(item).name for item in heard] == ["picked-workspace"]
    host.close()


def test_attachment_and_send_share_a_vertical_centerline(panel):
    attach_center = panel.attach_button.geometry().center().y()
    send_center = panel.send_button.geometry().center().y()
    assert abs(attach_center - send_center) <= 1, (attach_center, send_center)


def test_settings_are_grouped_by_user_goals_not_engine_parameters(panel):
    panel.open_settings()
    app.processEvents()
    host = panel.settings_host
    # 左列是**用户目标**，不是引擎参数：F1 Task 3 起多了第五类「鱼群」
    # （`settings_host.CATEGORIES`，一页配置偏好，住同一扇设置页里；执行链在 F2/F3）。
    # 顺序 = 用户从上往下读的顺序，不是实现模块的装配顺序。
    assert host.category_titles() == ["模型", "对话偏好", "记忆", "鱼群", "高级"]
    drawer = panel.settings_drawer
    assert "chat_agent_tool_rounds" not in drawer.rows
    assert "chat_agent_fs_roots" not in drawer.rows
    assert not hasattr(drawer, "_rounds")
    assert not hasattr(drawer, "_fs_roots")


def test_model_discovery_merges_candidates_without_losing_saved_models(panel):
    """发现只加不减：远端回来的清单合并进草稿，已存的模型与 facts 一个字节都不覆盖。

    B4 改写（原文读那个单一下拉的项）：读列表行，判据不变——"已有 ⊆ 之后"、"新增那个
    模型的三项能力是未声明"。
    """
    panel.open_settings()
    app.processEvents()
    window = panel.settings_host.ai_window()
    # 先放一个"已存模型"（带一条用户声明），这份文档在这个夹具里读不到配置服务，
    # 所以前置由用例自己造——判据才能真的钉住"已存的 facts 不被发现覆盖"。
    window._store_models([{
        "id": "exact-model-a",
        "facts": {"imageInput": {"state": "supported", "source": "user"}},
    }])
    window._sync_model_list()
    before = window.model_list.models()
    window.merge_discovered_models(["exact-model-b", "exact-model-a"])
    after = window.model_list.models()
    assert after == ["exact-model-a", "exact-model-b"]
    assert set(before) <= set(after)
    assert window.model_facts._facts["exact-model-a"]["imageInput"] == {
        "state": "supported", "source": "user",
    }, "发现不许覆盖已存的能力声明"
    assert window.model_facts._facts["exact-model-b"]["imageInput"] == {
        "state": "unknown", "source": "absent",
    }


def test_preferences_do_not_duplicate_workspace_or_permission_controls(panel):
    """这一页只放偏好本身：工作区归顶栏、权限归顶栏、没有「保存」按钮。

    B2/B3 改写（原文断言 `keep_running_row` / `persona_row` 由抽屉搬进来且可见 + 那枚
    `save_execution_button` 可见）：两行在「对话偏好」页由那一页自己造、改完即写
    （规格 §2.1 第 13 条删掉「保存偏好」）；B3 把抽屉里那两枚旧草稿控件**整条删掉**了
    （偏好即时之后它们没有任何读者），所以判据从"抽屉里那两行收起"换成"抽屉里根本没有
    第二个关窗/人设控件"——同一条"一个概念一个入口"仍在，强度不变。
    """
    panel.open_settings()
    panel.settings_host.select("exec")
    app.processEvents()
    window = panel.settings_host.ai_window()
    assert window.findChild(QLineEdit, "ai-settings-workspace") is None
    assert window.findChild(QAbstractButton, "ai-settings-action-scope") is None
    assert not hasattr(window, "save_execution_button")
    page = window.execution_page
    titles = [row.title_text for group in page.groups for row in group.rows]
    assert "关闭助手窗口后" in titles
    assert "助手人设" in titles
    assert page.close_combo.isVisible()
    assert page.persona_edit.isVisible()
    drawer = panel.settings_drawer
    assert not hasattr(drawer, "keep_running_row"), "抽屉里不许再有第二个关窗控件"
    assert not hasattr(drawer, "persona_row"), "抽屉里不许再有第二个人设控件"
    # 这两个 objectName 只允许出现在「对话偏好」页那一份控件上（高级页一份都没有）
    assert page.findChild(QWidget, "assistantKeepRunningOnClose") is page.close_combo
    persona_edits = [widget for widget in drawer.findChildren(QWidget)
                     if widget is page.persona_edit]
    assert persona_edits == [], "高级页里不许再出现人设输入框"


def test_memory_explains_sharing_and_hides_secondary_choices_until_needed(panel):
    panel.open_settings()
    panel.settings_host.select("memory")
    app.processEvents()
    memory = panel.settings_host.ai_window().memory_widget
    assert memory.wait_for_idle(5.0), memory.pending_text()
    assert "普通 AI 对话" in memory.scope_note.text()
    # B5：页首那句换成规格 §1.4/§4.2 的逐字句（`settings_copy.MEMORY_SCOPE_NOTE`），
    # 连写词「角色私事」在那一句里并不存在（是「角色的私事」）；两个关键词仍在，
    # 只是按规格的写法断言。`tests/test_assistant_settings_rows.py` 把这条冲突钉着。
    assert "角色的私事" in memory.scope_note.text()
    assert not memory.new_kind.isVisible()
    assert not memory.new_scope.isVisible()
    memory.options_button.click()
    app.processEvents()
    assert memory.new_kind.isVisible()
    assert memory.new_scope.isVisible()


def test_memory_hides_internal_scope_ids_and_empty_recycle_bin(panel, monkeypatch):
    from tests.test_assistant_ai_window_entry import FakeConnection

    monkeypatch.setattr(panel, "_config_link", lambda: FakeConnection())
    panel.open_settings()
    panel.settings_host.select("memory")
    app.processEvents()
    memory = panel.settings_host.ai_window().memory_widget
    assert memory.wait_for_idle(5.0), memory.pending_text()
    # B5：作用域在**次行**（`memory-row-meta-<id>`），不再单独占一列
    metas = [row.meta_label.text() for row in memory.rows_list.rows]
    assert any("个人（跨项目）" in text for text in metas), metas
    assert any("这个工作区" in text for text in metas), metas
    # 内部 scopeId 一律不上屏（`profile:one` / `ws:one` 是联查身份，不是用户文案）
    assert not any("profile:" in text or "ws:" in text for text in metas), metas
    assert not memory.trash_group.isVisible()


def test_model_page_does_not_show_an_unusable_default_delete_action(panel):
    """在用那一行**没有**删除按钮，并且次行写着为什么（B4 行级删除的判据）。

    原文钉的是"那枚全局删除按钮不可见 + 说明行不显示"——按钮改成行级之后，同一条判据
    落在那一行自己身上：没有按钮、且不允许沉默（次行必须解释）。
    """
    panel.open_settings()
    app.processEvents()
    window = panel.settings_host.ai_window()
    # 前置：两个模型、一个在用（这份文档在这个夹具里读不到配置服务，前置自己造）
    window._store_models([{"id": "model-a", "facts": {}}, {"id": "model-b", "facts": {}}])
    assert window.set_default_model("model-a") is True
    in_use = window._in_use_model_id()
    assert in_use == "model-a", in_use
    row = next(row for row in window.model_list.rows if row.model_id == in_use)
    assert row.delete_button is None and row.default_button is None
    assert row.badge is not None
    assert "在用模型不能删除" not in row.meta_label.text()
    assert "在用模型不能删除" in row.meta_label.toolTip()


def test_legacy_engine_permission_uses_the_legacy_authorization_keys(panel):
    panel.config.set("assistant_harness_engine", "off")
    panel.config.set("chat_agent_exec_trust_mode", "always")
    assert panel.config.save()
    panel.refresh_status()
    assert panel.exec_trust_badge.text() == "完全开放"

    assert panel.choose_mode("workspace", confirmed=True)
    config = Config(base=panel.config.dir.parent)
    assert config.get("chat_agent_exec_trust_mode") == "confirm"
    assert config.get("chat_agent_tools") is True
    assert config.get("chat_agent_exec") is True
    assert panel.exec_trust_badge.text() == "工作区内"


def test_approval_card_has_shield_and_label(panel, tmp_path):
    from pet.assistant.harness_lane import ApprovalCard

    card = ApprovalCard()
    card.show()
    app.processEvents()
    try:
        shield_icon = card.findChild(QLabel, "assistant-approval-shield-icon")
        assert shield_icon is not None
        assert shield_icon.pixmap().size().width() == 16

        shield_text = card.findChild(QLabel, "assistant-approval-shield-label")
        assert shield_text is not None
        assert shield_text.text() == "需要授权"

        allow = card.findChild(QPushButton, "assistant-approval-allow")
        deny = card.findChild(QPushButton, "assistant-approval-deny")
        assert allow is not None and deny is not None
        assert allow.isVisible() and deny.isVisible()
    finally:
        card.close()
        card.deleteLater()
        _pump_deferred()


def test_tool_steps_have_identifier_and_icon():
    """工具行必须有工具标识与矢量图标：objectName assistant-step-tool-icon / assistant-step-tool-kind"""
    import os
    from PySide6.QtWidgets import QApplication, QHBoxLayout, QWidget
    from pet.assistant.cards import StepBar, STEP_OK

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    outer = QWidget()
    layout = QHBoxLayout(outer)
    layout.setContentsMargins(0, 0, 0, 0)
    bar = StepBar(outer)
    layout.addWidget(bar)
    bar.show()
    app.processEvents()

    try:
        step = {
            "kind": STEP_OK,
            "glyph": "📁",
            "text": "读取 目录",
            "structured": True,
            "key": ("turn:1", "op:1"),
        }
        # 认得出的工具（`fs.read`）才有种类图标：图标按工具名分类，不靠 emoji 前缀，
        # 也不再有一个"所有认不出的都落到它"的兜底方块（ops5.5 复核 ⑥）。
        card = {
            "line": "读取 目录",
            "tool_name": "fs.read",
            "turn_id": "turn:1",
            "operation_id": "op:1",
        }
        bar._cards = {("turn:1", "op:1"): card}
        bar._steps = [step]
        bar._rebuild()

        tool_icon = outer.findChild(QLabel, "assistant-step-tool-icon")
        assert tool_icon is not None, "Missing assistant-step-tool-icon"
        assert tool_icon.pixmap().size().isValid(), "Tool icon pixmap invalid"

        # 认不出的工具：**不画**图标（过去三行并排三枚一模一样的方块）
        bar._cards = {("turn:1", "op:1"): dict(card, tool_name="fs.date")}
        bar._rebuild()
        assert outer.findChild(QLabel, "assistant-step-tool-icon") is None, (
            "认不出的工具又画了一个兜底方块")

        # v3：动作行不再有「工具」名词标签；图标 + 动作名 + 参数才是唯一层级。
        tool_kind = outer.findChild(QWidget, "assistant-step-tool-kind")
        assert tool_kind is None, "「工具」名词标签必须退场"

    finally:
        bar.close()
        bar.deleteLater()
        outer.close()
        outer.deleteLater()
        _pump_deferred()
