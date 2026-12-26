# -*- coding: utf-8 -*-
"""多连接、每连接多模型的设置页契约（不联网）。"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import settings_copy  # noqa: E402
from pet.assistant.ai_settings import AiSettingsWindow  # noqa: E402
from pet.assistant.ai_settings_client import PAGE_MODELS  # noqa: E402
from tests.test_assistant_ai_window_entry import FakeConnection  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, app  # noqa: E402


class CatalogConnection(FakeConnection):
    def __init__(self):
        self.document = {
            "connections": [
                {
                    "connectionId": "conn:one",
                    "protocol": "openai_chat",
                    "baseUrl": "https://api.deepseek.com/v1",
                    "credentialRef": "provider/one",
                    "models": [
                        {"id": "ds-a", "facts": {"imageInput": {"state": "supported", "source": "user"}}},
                        {"id": "ds-b", "facts": {}},
                    ],
                },
                {
                    "connectionId": "conn:two",
                    "protocol": "anthropic_messages",
                    "baseUrl": "https://api.anthropic.com/v1",
                    "credentialRef": "provider/two",
                    "models": [{"id": "claude-a", "facts": {}}, {"id": "claude-b", "facts": {}}],
                },
            ],
            "assistantModelRef": {
                "connectionId": "conn:one", "modelId": "ds-a", "protocol": "openai_chat",
            },
        }
        self.revision = 7
        super().__init__(handler=self._handle)

    def _handle(self, method, params):
        if method == "config.get":
            if params.get("namespace") == PAGE_MODELS:
                return {"kind": "config.get", "revision": self.revision,
                        "document": self.document, "present": True}
            return {"kind": "config.get", "revision": 2, "present": True, "document": {
                "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/ws"},
                "execTier": "workspace", "approvalMode": "ask",
            }}
        if method == "config.patch":
            patch = params["patch"]
            self.document.update(patch)
            self.revision += 1
            return {"kind": "config.patch", "revision": self.revision,
                    "document": self.document, "activation": "applied"}
        if method == "runtime.describe":
            return {"workspaceRoot": "D:/fake/ws", "workspaceId": "ws:one"}
        raise AssertionError(method)


@pytest.fixture
def window():
    from pet.assistant.ai_settings_client import AiSettingsClient

    connection = CatalogConnection()
    widget = AiSettingsWindow(AiSettingsClient(connection))
    assert widget.wait_for_idle(), "initial config load did not settle"
    try:
        yield widget, connection
    finally:
        widget.close()
        widget.deleteLater()
        _pump_deferred()


def _models(window):
    """这一条连接的模型清单（B4：读列表行，不再读那个单一下拉）。"""
    return window.model_list.models()


def test_switching_connections_preserves_each_form_and_model_list(window):
    widget, _ = window
    assert widget.connection_combo.count() == 2
    assert _models(widget) == ["ds-a", "ds-b"]

    index = widget.connection_combo.findData("conn:two")
    widget.connection_combo.setCurrentIndex(index)
    widget.connection_combo.activated.emit(index)
    assert widget.base_url_edit.text() == "https://api.anthropic.com/v1"
    assert _models(widget) == ["claude-a", "claude-b"]
    widget.base_url_edit.setText("https://gateway.example/v1")

    index = widget.connection_combo.findData("conn:one")
    widget.connection_combo.setCurrentIndex(index)
    widget.connection_combo.activated.emit(index)
    assert widget.base_url_edit.text() == "https://api.deepseek.com/v1"
    index = widget.connection_combo.findData("conn:two")
    widget.connection_combo.setCurrentIndex(index)
    widget.connection_combo.activated.emit(index)
    assert widget.base_url_edit.text() == "https://gateway.example/v1"

    document = widget._compose(PAGE_MODELS, widget._draft(PAGE_MODELS).document)
    assert [row["baseUrl"] for row in document["connections"]] == [
        "https://api.deepseek.com/v1", "https://gateway.example/v1",
    ]
    assert document["connections"][0]["models"][0]["facts"]["imageInput"]["state"] == "supported"
    # B4：保存**不替用户换默认模型**。改 B 连接的地址不该把顶栏显示的那个模型搬到 B——
    # 默认模型只由「设为默认」（或首次接入）决定。
    assert document["assistantModelRef"]["connectionId"] == "conn:one"
    # 而在 B 上点一次「设为默认」，它就是 B 的那个模型。
    assert widget.set_default_model("claude-b") is True
    assert widget.wait_for_idle()
    document = widget._compose(PAGE_MODELS, widget._draft(PAGE_MODELS).document)
    assert document["assistantModelRef"] == {
        "connectionId": "conn:two", "modelId": "claude-b", "protocol": "anthropic_messages"}


def test_add_connection_and_discovery_write_the_whole_catalog_right_away(window):
    """加一家 + 发现两个模型：**当场**就写进文档（这一页没有保存按钮可等）。

    改前这里要点一次 `save_models_button`；2026-11-25 起每一笔改动自己就是一次写入。

    另一条同批钉住的语义：`assistantModelRef` **不跟着**新加的那一家走（B4 的裁定：
    保存/写入不替用户换默认模型）。改前这条断言之所以看着成立，是因为保存成功后整页
    重读把 `_connection_id` 又搬回了默认那一家的连接——两边一起变，断言恒真。现在写入
    不重读（页面停在用户正在填的那一家），默认模型仍留在 `conn:one`。
    """
    widget, connection = window
    widget.add_connection_button.click()
    assert widget.connection_combo.count() == 3
    assert widget._connection_id.startswith("conn:")
    added = widget._connection_id
    widget.merge_discovered_models(["new-model-b", "new-model-a"])
    assert _models(widget) == ["new-model-a", "new-model-b"]
    assert widget.wait_for_idle()
    app.processEvents()

    assert len(connection.document["connections"]) == 3
    assert [row["connectionId"] for row in connection.document["connections"][:2]] == [
        "conn:one", "conn:two",
    ]
    new_rows = [row for row in connection.document["connections"]
                if row["connectionId"] == added]
    assert [row["id"] for row in new_rows[0]["models"]] == ["new-model-a", "new-model-b"]
    assert connection.document["assistantModelRef"]["connectionId"] == "conn:one", (
        "写入不替用户换默认模型：默认还留在原来那一家的那个模型上")
    assert connection.document["connections"][0]["models"][0]["facts"]["imageInput"]["state"] == (
        "supported")


def test_unsaved_key_cannot_leak_into_another_connection(window):
    widget, _ = window
    widget.api_key_edit.setText("secret-not-to-be-moved")
    index = widget.connection_combo.findData("conn:two")
    widget.connection_combo.setCurrentIndex(index)
    widget.connection_combo.activated.emit(index)
    assert widget._connection_id == "conn:one"
    assert settings_copy.MODEL_KEY_FIRST_SWITCH in widget.status.text()
    assert widget._credential_ref == "provider/one"


def test_deleting_in_one_connection_never_touches_the_other_connections_same_name(window):
    """同名模型只在**自己那一条连接**里被删：确认就是写盘，另一条一个字节都不动。

    改前这条用例钉的是"待删标记跟着连接走"（`_pending_delete`）；即时写入之后没有待删
    标记这回事了，判据直接落在盘上：A 删掉 `x`，B 的 `x` 还在。
    """
    widget, connection = window
    connection.document["connections"][1]["models"].append({"id": "x", "facts": {}})
    connection.document["connections"][0]["models"].append({"id": "x", "facts": {}})

    index = widget.connection_combo.findData("conn:one")
    assert index >= 0
    widget.connection_combo.setCurrentIndex(index)
    widget.connection_combo.activated.emit(index)

    widget._ask_delete_model("x")
    widget._on_delete_confirmed("x")
    assert widget.wait_for_idle()
    app.processEvents()

    assert "x" not in [row["id"] for row in connection.document["connections"][0]["models"]], (
        "确认删除之后文档里还留着这个模型")
    # 换到 B：它自己的同名模型**逐字还在**（未被这次删除、也未被这次写入碰过）
    index = widget.connection_combo.findData("conn:two")
    widget.connection_combo.setCurrentIndex(index)
    widget.connection_combo.activated.emit(index)
    widget._on_save(PAGE_MODELS)
    assert widget.wait_for_idle()
    app.processEvents()

    conn_two_models = [row["id"] for row in connection.document["connections"][1]["models"]]
    assert "x" in conn_two_models
