# -*- coding: utf-8 -*-
"""鱼群角色跑不起来时，给的是**可点的下一步**，不是一句让用户自己去别的页找的话。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` §4 P1）：力工行上写着
「去「模型」页给「力工连接」补上密钥，这个角色才能用。」——产品明明算出了缺哪把密钥、
属于哪条连接，却把最后三步（点模型页 / 在下拉里找连接 / 滚到密钥格）交给用户。

这一份钉：

1. 缺密钥 / 没声明窗口的行上有一枚**可点**动作，文案说清去哪儿（"去补密钥" / "补上下文"），
   键盘可达（StrongFocus）且有可访问名；
2. 点了它把 `(连接, 模型, 状态)` 交给宿主注入的回调——页面自己不认识设置宿主；
3. 宿主那一侧落到**正确的连接**并把焦点放进**那一格**（密钥框 / 能力窗口）；
4. 没有回调时按钮不出现（不摆一颗按了没反应的按钮）。
"""

from __future__ import annotations

import copy
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import fish_catalog, settings_copy  # noqa: E402
from pet.assistant.ai_settings_client import PAGE_MODELS, Draft  # noqa: E402
from pet.assistant.fish_settings import FishSettingsWidget  # noqa: E402
from tests.test_assistant_fish_settings import _document  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 6) -> None:
    for _ in range(times):
        app.processEvents()


class _Client:
    """只应答 `config.get`（这一份用例不保存）。"""

    def __init__(self, document: dict) -> None:
        self.document = document

    def load(self, namespace):
        assert namespace == PAGE_MODELS
        return Draft(namespace, copy.deepcopy(self.document), 1)


def _checker(document):
    """两条连接的凭据状态：主连接有 key，力工连接没有。"""
    return {"conn:main": fish_catalog.CREDENTIAL_PRESENT,
            "conn:work": fish_catalog.CREDENTIAL_MISSING_KEY}


def _widget(tmp_path, *, on_fix=None, checker=None, document=None):
    doc = document if document is not None else _document()
    doc["fishSchool"] = {"enabled": True, "roles": [
        {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
         "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
         "enabled": True, "instructions": ""},
        {"roleId": "reviewer", "name": "审核肥鱼", "kind": "reviewer",
         "modelRef": {"connectionId": "conn:main", "modelId": "main-model"},
         "enabled": True, "instructions": ""},
    ]}
    widget = FishSettingsWidget(_Client(doc),
                                credential_checker=checker or _checker,
                                on_fix=on_fix)
    widget.widget.resize(720, 700)
    widget.widget.show()
    _pump()
    return widget


def _row(widget, role_id):
    return next(row for row in widget.role_rows if row.role_id == role_id)


def test_the_missing_key_row_offers_a_clickable_next_step(tmp_path):
    calls: list[tuple] = []
    widget = _widget(tmp_path, on_fix=lambda *args, **kwargs: calls.append((args, kwargs)))
    try:
        row = _row(widget, "executor")
        assert row.merged_state() == fish_catalog.STATE_MISSING_KEY
        button = row.fix_button
        assert not button.isHidden(), "缺密钥的行必须摆出可点的下一步"
        assert button.text() == settings_copy.FISH_FIX_KEY
        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus, "键盘要够得到"
        assert button.accessibleName(), "读屏要念得出这一颗做什么"
        button.click()
        _pump()
        assert calls, "点了没有把目标交出去"
        args, kwargs = calls[0]
        assert args[0] == "conn:work"
        assert args[1] == "work-model"
        assert (args[2] if len(args) > 2 else kwargs.get("state")) == fish_catalog.STATE_MISSING_KEY
    finally:
        widget.widget.deleteLater()


def test_a_working_row_has_no_fix_button(tmp_path):
    widget = _widget(tmp_path)
    try:
        row = _row(widget, "reviewer")
        assert row.merged_state() == fish_catalog.STATE_READY
        assert row.fix_button.isHidden(), "能用的角色不许摆一颗补东西的按钮"
    finally:
        widget.widget.deleteLater()


def test_the_missing_limits_row_offers_the_window_fix(tmp_path):
    calls: list[tuple] = []
    document = _document()
    # 力工连接上的模型不再声明窗口/输出：这一档是"派不出去"的第三种原因
    for connection in document["connections"]:
        if connection["connectionId"] == "conn:work":
            connection["models"][0]["facts"].pop("maxOutputTokens")
    widget = _widget(tmp_path, on_fix=lambda *a, **k: calls.append((a, k)),
                     checker=lambda _doc: {"conn:work": fish_catalog.CREDENTIAL_PRESENT,
                                           "conn:main": fish_catalog.CREDENTIAL_PRESENT},
                     document=document)
    try:
        row = _row(widget, "executor")
        assert row.merged_state() == fish_catalog.STATE_MISSING_LIMITS
        assert not row.fix_button.isHidden()
        assert row.fix_button.text() == settings_copy.FISH_FIX_LIMITS
        row.fix_button.click()
        _pump()
        assert calls and calls[0][0][0] == "conn:work"
        assert calls[0][0][2] == fish_catalog.STATE_MISSING_LIMITS
    finally:
        widget.widget.deleteLater()


def test_without_a_host_callback_the_button_is_not_shown(tmp_path):
    """没有宿主可跳（例如单独装的页面 / 用例）时不摆死按钮。"""
    widget = _widget(tmp_path)
    try:
        row = _row(widget, "executor")
        assert row.merged_state() == fish_catalog.STATE_MISSING_KEY
        assert row.fix_button.isHidden()
    finally:
        widget.widget.deleteLater()


# ---------------------------------------------------------------- 宿主那一跳
def _panel_with_two_connections(tmp_path):
    """一扇设置页，文档里两条连接（conn:main / conn:work），与 `_document()` 同源。"""
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_fish_settings import StoreConnection
    from tests.test_assistant_panel import _FakeService

    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    connection = StoreConnection(_document())
    panel._config_link = lambda: HarnessConfigLink(lambda: connection)
    panel.resize(1440, 900)
    panel.show()
    panel.open_settings()
    _pump(10)
    return panel, connection


def test_the_host_lands_on_the_right_connection_and_focuses_the_key_field(tmp_path):
    """从鱼群页跳进「模型」页：连接已经选好、焦点已经在密钥框（不是让用户自己找）。"""
    from pet.assistant import settings_host

    panel, _connection = _panel_with_two_connections(tmp_path)
    try:
        host = panel.settings_host
        window = host.ai_window()
        assert host.current_category() == settings_host.CATEGORY_MODELS
        assert host.open_models_at("conn:work", "work-model", "missing_key") is True
        assert window.connection_combo.currentData() == "conn:work"
        assert QApplication.focusWidget() is window.api_key_edit
        assert "conn:work" in window.status.text() or "力工连接" in window.status.text()
    finally:
        panel.close()
        panel.deleteLater()


def test_a_connection_that_is_gone_is_named_not_guessed(tmp_path):
    from pet.assistant import settings_host

    panel, _connection = _panel_with_two_connections(tmp_path)
    try:
        host = panel.settings_host
        window = host.ai_window()
        before = window.connection_combo.currentData()
        assert host.open_models_at("conn:nope", "", "missing_key") is False
        assert window.connection_combo.currentData() == before, "找不到就不许换到别的连接"
        assert "conn:nope" in window.status.text(), window.status.text()
    finally:
        panel.close()
        panel.deleteLater()


def test_saving_the_models_page_does_not_eat_the_fish_draft(tmp_path):
    """模型页存完之后鱼群页只刷新事实：用户还没保存的草稿还在。"""
    from pet.assistant import settings_host

    panel, _connection = _panel_with_two_connections(tmp_path)
    try:
        host = panel.settings_host
        window = host.ai_window()
        fish = window.fish_widget
        host.select(settings_host.CATEGORY_FISH)
        _pump()
        if not fish.school_switch.isChecked():
            fish.school_switch.click()
        _pump()
        assert fish.has_unsaved_draft() is True
        window.saved.emit()           # 模型页保存成功的那一下
        _pump()
        assert fish.has_unsaved_draft() is True, "模型页保存不许顺手撤掉鱼群的草稿"
        assert fish.school_switch.isChecked() is True
    finally:
        panel.close()
        panel.deleteLater()
