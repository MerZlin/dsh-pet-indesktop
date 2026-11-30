# -*- coding: utf-8 -*-
"""「AI 与助手」面板：两页、首屏能选协议与模型、保存说清什么时候生效。

控件级断言（`setObjectName` + 文本），不做像素审查——实机目视属于 E4，未覆盖项写进
报告。面板的判据在 `ai_settings_client`，这里只证明接线没接错：协议下拉只有服务端
列的协议、执行档用人话、保存后状态行按 `activation` 说话、冲突时草稿还在。
"""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant.ai_settings import AiSettingsWindow  # noqa: E402
from pet.assistant.ai_settings_client import (  # noqa: E402
    PAGE_EXECUTION,
    PAGE_MODELS,
    AiSettingsClient,
    ProbeResult,
)
from pet.assistant.mode_chip import ModeChipMixin  # noqa: E402
from pet.config import Config  # noqa: E402


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


class FakeConnection:
    """只会 `call(method, params)` 的替身；**文档是可变的**（模式位那一枚 chip 会写它）。"""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.patch_reply: dict = {}
        self.revision = 1
        self.execution = {
            "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake"},
            "execTier": "workspace",
            "approvalMode": "ask",
        }
        #: `runtime.describe` 报的"这条连接真的在用的审批档"（空串 = 与文档同一档）。
        self.live_approval = ""

    def call(self, method: str, params: dict):
        self.calls.append((method, dict(params)))
        if method == "config.schema":
            return {
                "schemaVersion": "pet-config-v1",
                "protocols": ["openai_chat"],
                "namespaces": [
                    {"id": PAGE_MODELS, "title": "模型与连接", "fields": []},
                    {"id": PAGE_EXECUTION, "title": "工作区与执行", "fields": []},
                ],
            }
        if method == "config.get":
            if params["namespace"] == PAGE_MODELS:
                return {
                    "revision": 1,
                    "present": True,
                    "document": {
                        "connections": [
                            {
                                "connectionId": "conn:one",
                                "protocol": "openai_chat",
                                "baseUrl": "https://api.example.invalid/v1",
                                "models": [{"id": "exact-model-a", "facts": {}}],
                            }
                        ],
                        "assistantModelRef": {
                            "connectionId": "conn:one",
                            "modelId": "exact-model-a",
                        },
                    },
                }
            return {"revision": self.revision, "present": True,
                    "document": dict(self.execution)}
        if method == "config.patch":
            if self.patch_reply:
                return self.patch_reply
            # 没有既定答复时按"服务端收下了"处理：这是模式位那条真写路径的替身，
            # 后面对这一份文档的读取必须看得见它。
            document = dict(self.execution)
            document.update(params.get("patch") or {})
            self.execution = document
            self.revision += 1
            return {
                "kind": "config.patch",
                "namespace": params["namespace"],
                "revision": self.revision,
                "document": dict(document),
                "activation": "next_turn",
                "replayed": False,
                "revokeImmediate": False,
            }
        if method == "runtime.describe":
            return {
                "modelId": "exact-model-a",
                "modelAgreesWithConfiguration": True,
                "workspaceRoot": "D:/fake",
                "workspaceId": "ws:one",
                "approvalMode": self.live_approval or self.execution.get("approvalMode", ""),
            }
        raise AssertionError(method)


def build(app, *, probe=None, replies=None, execution=None, live_approval=None, config=None):
    connection = FakeConnection()
    if replies:
        connection.patch_reply = replies
    if execution is not None:
        connection.execution = dict(execution)
    if live_approval is not None:
        connection.live_approval = live_approval
    window = AiSettingsWindow(
        AiSettingsClient(connection), session_id="session:slot0", probe=probe, config=config
    )
    return window, connection


def test_the_panel_has_two_pages_and_a_custom_protocol_selector(app):
    window, _ = build(app)
    titles = [window.tabs.tabText(index) for index in range(window.tabs.count())]
    assert titles == ["模型与连接", "对话偏好"]
    assert window.protocol_combo.isVisibleTo(window)
    window.provider_combo.setCurrentText("Gemini")
    assert not window.protocol_combo.isVisibleTo(window)
    window.provider_combo.setCurrentText("自定义")
    assert window.protocol_combo.isVisibleTo(window)
    window.base_url_edit.setText("https://api.example.invalid/v1")
    # 首屏就能看到现在选的模型与端点，不需要先点开什么（B4：模型从单一下拉换成列表，
    # 判据不变——"现在在用哪个"必须一眼看得见，且它在列表里戴着「在用」）。
    assert window.base_url_edit.text() == "https://api.example.invalid/v1"
    assert window.model_list.models() == ["exact-model-a"]
    assert window.model_list.in_use == "exact-model-a"
    window.deleteLater()


def test_the_execution_page_has_no_tier_controls(app):
    window, _ = build(app)
    assert not hasattr(window, "tier_combo")
    assert not hasattr(window, "tier_label")
    window.deleteLater()


def test_a_commit_says_when_it_takes_effect(app):
    window, _ = build(
        app,
        replies={
            "kind": "config.patch",
            "namespace": PAGE_EXECUTION,
            "revision": 2,
            "document": {
                "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake"},
                "execTier": "workspace",
                "approvalMode": "ask",
            },
            "activation": "applied",
            "replayed": False,
            "revokeImmediate": True,
        },
    )
    window._on_save(PAGE_EXECUTION)
    assert "已保存" in window.status.text()
    assert "已生效" in window.status.text()
    window.deleteLater()


def test_the_connection_test_reports_a_real_result_and_refuses_to_fake_one(app):
    window, _ = build(app, probe=lambda target: ProbeResult(True, "ok", "连上了，端点列出 3 个模型"))
    window._on_test_connection()
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    window._probe_thread.finished.connect(loop.quit)
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    app.processEvents()
    assert "连上了" in window.status.text()

    window_without_probe, _ = build(app, probe=None)
    window_without_probe._on_test_connection()
    assert "没有可用的探测入口" in window_without_probe.status.text()
    window.deleteLater()
    window_without_probe.deleteLater()


# ---------------------------------------------------------------------------
# 工作区身份：改路径 = 换身份，同一次 patch 里重算
# ---------------------------------------------------------------------------


def _committed(namespace: str, document: dict) -> dict:
    return {
        "kind": "config.patch",
        "namespace": namespace,
        "revision": 2,
        "document": document,
        "activation": "next_turn",
        "replayed": False,
        "revokeImmediate": False,
    }


def test_the_workspace_page_has_no_background_explanation_or_rebind_button(app):
    from PySide6.QtWidgets import QWidget

    window, _ = build(app)
    for name in ("ai-settings-workspace-note", "ai-settings-workspace-rebind"):
        assert window.findChild(QWidget, name) is None
    window.deleteLater()


# ---------------------------------------------------------------------------
# 审批档：没有独立选择器，工作区路径保存不覆盖文档值
# ---------------------------------------------------------------------------


def _execution_page(window):
    from PySide6.QtWidgets import QScrollArea

    page = window.findChild(QScrollArea, "ai-settings-page-execution")
    assert page is not None, "找不到「对话与工作区」那一页"
    return page


def test_the_execution_page_has_only_scope_and_conditional_search_engine_combos(app, tmp_path):
    """执行页只有联网搜索设置，没有动作范围控件与工作区编辑。"""
    from PySide6.QtWidgets import QAbstractButton, QAbstractSpinBox, QCheckBox, QComboBox, QLineEdit

    config = Config(base=tmp_path)
    config.set("chat", {**config.get("chat", {}), "web_search": {"enabled": False}})
    window, _ = build(app, config=config)
    assert not hasattr(window, "approval_combo")

    page = _execution_page(window)
    window.tabs.setCurrentWidget(page)
    assert window.tabs.currentWidget() is page

    # 无动作范围控件
    scope_combo = page.findChild(QComboBox, "ai-settings-action-scope")
    assert scope_combo is None, "执行页不应有动作范围选择器"

    # 无工作区编辑框
    workspace_edit = page.findChild(QLineEdit, "ai-settings-workspace")
    assert workspace_edit is None, "执行页不应有工作区路径输入框"

    # 只有联网搜索控件
    search_toggle = page.findChild(QAbstractButton, "assistantWebSearchEnabled")
    assert search_toggle is not None and search_toggle.isVisibleTo(window)
    assert not search_toggle.isChecked()

    search_engine = page.findChild(QComboBox, "assistantWebSearchEngine")
    assert search_engine is not None

    # 执行页无数字框和勾选框
    assert page.findChildren(QAbstractSpinBox) == []
    assert page.findChildren(QCheckBox) == []

    # 关掉联网搜索时来源不可选（B2 起不再整行隐藏：组的形状不跟着开关变，"现在不生效"
    # 由控件禁用表达——见 `tests/test_assistant_settings_search.py` 的同一条口径）
    search_toggle.click()
    assert search_toggle.isChecked()
    assert search_engine.isEnabled()
    search_toggle.click()
    assert not search_toggle.isChecked()
    assert not search_engine.isEnabled()

    assert not hasattr(window, "approval_label")
    window.deleteLater()


class _ChipHost(ModeChipMixin):
    """只带 `config` 与到配置服务那条接线的壳：模式位那套 `choose_mode` 要的就是这两样。"""

    def __init__(self, config, link):
        self.config = config
        self._link = link

    def _config_link(self):
        return self._link


class _FakeConfig(dict):
    """`mirror_launch_keys` 要的配置面：`get`（dict 自带）+ `set` + `save`。"""

    def __init__(self):
        super().__init__()
        self.saved = 0

    def set(self, key, value):
        self[key] = value

    def save(self):
        self.saved += 1


def test_changing_the_chip_still_updates_the_saved_modes(app, monkeypatch):
    """改了输入区那枚 chip ⇒ 设置页这一行跟着显示新档（不是两份各自记的值）。

    这条用的是**真的**写路径：`ModeChipMixin.choose_mode` → `HarnessConfigLink.set_mode`
    → 同一个 `config.patch`（`harness.execution`）。设置页只是同一个服务的读者，所以
    "改一处、两处都对得上"是走出来的，不是断言想象出来的。唯一被替掉的是那张模态确认框
    （`tests/conftest.py` 的 autouse 夹具本来就把它换成返回 No 的桩）。
    """
    from pet.assistant import mode_chip as chip_mod
    from pet.assistant.harness_config import HarnessConfigLink

    window, connection = build(app)  # 文档里是 workspace × ask
    assert not hasattr(window, "approval_label")

    monkeypatch.setattr(chip_mod, "confirm_mode_change", lambda parent, mode: True)
    monkeypatch.setenv("DSH_PET_ASSISTANT_ENGINE", "pipe")
    config = _FakeConfig()
    host = _ChipHost(config, HarnessConfigLink(lambda: connection))
    assert host.choose_mode("host-auto") is True, "chip 没把这一档写下去"

    assert connection.execution["execTier"] == "host-auto", connection.execution
    assert connection.execution["approvalMode"] == "allow", (
        f"chip 选了本机自动执行，文档里的审批档没一起走：{connection.execution}")
    # 启动事实（子进程真的读过的那两个键）也由同一个 `mirror_launch_keys` 一起写。
    assert config.get("assistant_harness_approval") == "allow", dict(config)
    assert config.get("assistant_harness_exec_tier") == "host-auto", dict(config)
    assert config.saved >= 1, "启动事实只改了内存，没有落盘"

    window.reload()
    assert not hasattr(window, "approval_label")
    window.deleteLater()


def test_the_workspace_page_still_reports_a_missing_connection(app):
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient

    class Dead:
        def call(self, method, params=None):
            raise RuntimeError("引擎关着")

    unreadable = AiSettingsWindow(AiSettingsClient(Dead()), session_id="session:slot0")
    assert "读不到设置" in unreadable.status.text(), unreadable.status.text()
    assert not hasattr(unreadable, "approval_label")
    unreadable.deleteLater()


def test_save_after_engine_restart_refreshes_client_and_preserves_draft(app, tmp_path, monkeypatch):
    """P1 B: 引擎从 off 到 on 时，保存应刷新 client 并保留草稿，不重建页面。"""
    from pet.assistant.ai_settings import AiSettingsWindow
    from pet.assistant.ai_settings_client import AiSettingsClient, PAGE_EXECUTION

    config = Config(base=tmp_path)
    config.set("chat_agent_write_enabled", True)

    # 初始用“引擎关着”的链接构建 window
    class Dead:
        def call(self, method, params=None):
            raise RuntimeError("引擎关着")

    dead_link = Dead()
    window = AiSettingsWindow(
        AiSettingsClient(dead_link), session_id="session:test", config=config
    )

    # 把 window 的 _settings_owner 设为一个假的 owner，用于 connection_for
    owner = type('Owner', (), {'config': config})()
    window._settings_owner = owner

    # 修改草稿：假装用户编辑了一些内容
    draft = window._draft(PAGE_EXECUTION)
    draft.document = dict(draft.document, workspace={"workspaceId": "ws:new", "canonicalPath": "D:/new"})
    window._drafts[PAGE_EXECUTION] = draft

    # 模拟引擎重启：mock connection_for 返回一个新的 FakeConnection
    mock_connection = FakeConnection()
    mock_connection.patch_reply = {
        "kind": "config.patch",
        "namespace": PAGE_EXECUTION,
        "revision": 2,
        "document": {"workspace": {"workspaceId": "ws:new", "canonicalPath": "D:/new"},
                     "execTier": "workspace", "approvalMode": "ask"},
        "activation": "next_turn",
        "replayed": False,
        "revokeImmediate": False,
    }

    def mock_connection_for(_owner, _link=None):
        return mock_connection

    monkeypatch.setattr("pet.assistant.ai_settings_entry.connection_for", mock_connection_for)

    # 调用保存
    window._on_save(PAGE_EXECUTION)

    # 验证保存成功，且 mock 连接收到了 config.patch 调用
    assert "已保存" in window.status.text()
    patch_calls = [params for method, params in mock_connection.calls if method == "config.patch"]
    assert len(patch_calls) == 1
    # 验证补丁包含新草稿的内容
    patch = patch_calls[0]
    assert patch["patch"]["workspace"]["canonicalPath"] == "D:/new"

    window.deleteLater()


@pytest.mark.parametrize("rendered, stored", [
    ("ask", "allow"),
    ("allow", "deny"),
    ("deny", "ask"),
])
def test_the_settings_page_never_writes_back_the_approval_mode(app, rendered, stored):
    """补丁里的审批档恒等于**文档里的那一份**，不来自这一页的任何控件。

    修前这一行是 `document["approvalMode"] = self.approval_combo.currentData()`：取值来自
    一枚控件，而控件停在渲染那一刻的档上。现在「动手范围」走独立的即时保存；
    保存工作区时仍必须保留文档里的审批档，不能用渲染时的旧值覆盖。
    """
    window, sent = build(
        app,
        execution={
            "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake"},
            "execTier": "workspace",
            "approvalMode": rendered,
        },
    )
    draft = window._drafts[PAGE_EXECUTION]
    draft.document = dict(draft.document, approvalMode=stored)
    window._on_save(PAGE_EXECUTION)
    patch = [params["patch"] for method, params in sent.calls
             if method == "config.patch"][-1]
    assert patch["approvalMode"] == stored, (
        f"补丁里的审批档是 {patch['approvalMode']!r}，文档里是 {stored!r}："
        f"这一页从一个只读控件取了值，把它覆盖回渲染时那一档")
    window.deleteLater()

