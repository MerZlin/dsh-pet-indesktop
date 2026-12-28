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
from tests.test_assistant_panel import _pump_deferred  # noqa: E402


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
