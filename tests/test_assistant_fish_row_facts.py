# -*- coding: utf-8 -*-
"""鱼群角色行：默认只留"能选什么 / 现在什么状态 / 缺什么"，能力事实进披露区（P2 #7）。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` #7）：默认行不该是
"上下文 131072 · 输出 8192 · 图片 支持 · 工具 未知 · 思考 未知" 这种技术堆叠；
能力事实保留（不删、不把未知改 0），但收进既有披露区（`FISH_ROLE_DETAIL` = 说明、价格与实测）。
"""

from __future__ import annotations

import copy
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import fish_catalog, settings_copy  # noqa: E402
from pet.assistant.ai_settings_client import PAGE_MODELS, Draft  # noqa: E402
from pet.assistant.fish_settings import FishSettingsWidget  # noqa: E402
from tests.test_assistant_fish_settings import _document  # noqa: E402

app = QApplication.instance() or QApplication([])

FACT_TOKENS = ("上下文 ", "输出 ", "图片 ", "工具 ", "思考 ")


def _pump(times: int = 6) -> None:
    for _ in range(times):
        app.processEvents()


class _Client:
    def __init__(self, document):
        self.document = document

    def load(self, namespace):
        if namespace != PAGE_MODELS:
            return Draft(namespace, {"workspace": {"workspaceId": "ws:one"}}, 4)
        return Draft(namespace, copy.deepcopy(self.document), 1)


def _widget(document=None, *, checker=None):
    doc = document if document is not None else _document()
    doc["fishSchool"] = {"enabled": True, "roles": [
        {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
         "modelRef": {"connectionId": "conn:main", "modelId": "main-model"},
         "enabled": True, "instructions": ""},
    ]}
    widget = FishSettingsWidget(
        _Client(doc),
        credential_checker=checker or (lambda _doc: {"conn:main": fish_catalog.CREDENTIAL_PRESENT}),
        on_fix=lambda *a, **k: None)
    widget.widget.resize(720, 700)
    widget.widget.show()
    _pump()
    return widget


def test_the_default_row_is_state_only(tmp_path):
    widget = _widget()
    try:
        row = widget.role_rows[0]
        line = row.row.desc_label.text()
        for token in FACT_TOKENS:
            assert token not in line, (token, line)
        assert settings_copy.FISH_DUTY_LABELS["executor"] in line, line
        assert settings_copy.FISH_STATE_LABELS[fish_catalog.STATE_READY] in line, line
        # 连接与模型仍然在控件上（用户要能选），只是不再堆在那句话里
        assert row.model_combo.currentText()
    finally:
        widget.widget.deleteLater()


def test_the_capability_facts_move_into_the_existing_disclosure_unchanged(tmp_path):
    widget = _widget()
    try:
        row = widget.role_rows[0]
        detail = row.detail_text()
        # 2026-11-23 复审 P1：披露区的窗口/输出也走紧凑尺（`131k` / `8.2k`），
        # 不再摆 `131072` / `8192`——长整数只在设置页输入框里（那是唯一的精确输入面）。
        assert "上下文 131k" in detail, detail
        assert "输出 8.2k" in detail, detail
        # 未知仍是"未知"（不把未知改成 0/不支持）
        document = _document()
        for connection in document["connections"]:
            for model in connection["models"]:
                model["facts"].pop("toolCalling", None)
        assert "未知" in row.detail_text(), row.detail_text()
    finally:
        widget.widget.deleteLater()


def test_changing_the_model_refreshes_the_disclosure_facts(tmp_path):
    widget = _widget()
    try:
        row = widget.role_rows[0]
        current = row.model_combo.currentData()
        other = next(index for index in range(row.model_combo.count())
                     if isinstance(row.model_combo.itemData(index), tuple)
                     and len(row.model_combo.itemData(index)) == 2
                     and row.model_combo.itemData(index) != current
                     and row.model_combo.itemData(index)[1])
        row.model_combo.setCurrentIndex(other)
        _pump()
        assert "上下文 33k" in row.detail_text(), row.detail_text()
    finally:
        widget.widget.deleteLater()
