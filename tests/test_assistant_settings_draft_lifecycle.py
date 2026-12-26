# -*- coding: utf-8 -*-
"""鱼群单开关的即时保存：分类/会话切换后读取已提交值，保存不重复写入。"""

from __future__ import annotations

import copy
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import settings_copy  # noqa: E402
from pet.assistant.ai_settings_client import PAGE_EXECUTION, PAGE_MODELS  # noqa: E402
from pet.assistant.harness_config import HarnessConfigLink  # noqa: E402
from pet.assistant.panel import AssistantPanel  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_fish_settings import _document  # noqa: E402
from tests.test_assistant_panel import _FakeService  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 6) -> None:
    import time

    from pet.assistant import fish_settings

    for _ in range(times):
        app.processEvents()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        busy = []
        for widget in app.topLevelWidgets():
            busy.extend(obj for obj in widget.findChildren(fish_settings.FishSettingsWidget)
                        if getattr(obj, "is_busy", lambda: False)())
        if not busy:
            return
        app.processEvents()
        time.sleep(0.005)


class RecordingConnection:
    """按 `config_service` 语义应答 + 记下**每一次写**（草稿有没有被替用户提交）。"""

    def __init__(self) -> None:
        self.document = _document()
        self.document["fishSchool"] = {
            "enabled": False,
            "roles": [
                {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
                 "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
                 "enabled": True, "instructions": ""},
            ],
        }
        self.execution = {
            "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/ws"},
            "execTier": "workspace",
            "approvalMode": "ask",
        }
        self.revision = 3
        self.execution_revision = 4
        self.patches: list[dict] = []

    def call(self, method, params=None):
        payload = dict(params or {})
        if method == "config.schema":
            return {"schemaVersion": "pet-config-v1",
                    "protocols": ["openai_chat", "anthropic_messages"],
                    "namespaces": [], "execTierByWorkspace": []}
        if method == "config.get":
            if payload.get("namespace") == PAGE_EXECUTION:
                return {"kind": "config.get", "namespace": PAGE_EXECUTION, "present": True,
                        "revision": self.execution_revision,
                        "document": copy.deepcopy(self.execution)}
            return {"kind": "config.get", "namespace": PAGE_MODELS, "present": True,
                    "revision": self.revision, "document": copy.deepcopy(self.document)}
        if method == "config.patch":
            self.patches.append(payload)
            namespace = payload.get("namespace") or PAGE_MODELS
            document = payload.get("patch") or {}
            if namespace == PAGE_EXECUTION:
                self.execution = copy.deepcopy(document)
                self.execution_revision += 1
                revision = self.execution_revision
            else:
                self.document = copy.deepcopy(document)
                self.revision += 1
                revision = self.revision
            return {"kind": "config.patch", "namespace": namespace,
                    "committed": True, "activation": "applied", "revision": revision,
                    "document": copy.deepcopy(document)}
        if method == "runtime.describe":
            return {"kind": "runtime.describe", "workspaceRoot": "D:/fake/ws",
                    "workspaceId": "ws:one", "approvalMode": "ask",
                    "interpreterGrant": "workspace", "execTier": "workspace"}
        raise AssertionError(f"unexpected call {method}")


def _panel(tmp_path):
    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    connection = RecordingConnection()
    panel._config_link = lambda: HarnessConfigLink(lambda: connection)
    panel.resize(1440, 900)
    panel.show()
    panel.open_settings()
    _pump()
    return panel, connection


def _fish(panel):
    return panel.settings_host.ai_window().fish_widget


def _edit(fish):
    """一次真实的用户改动：拨动鱼群开关。"""
    if not fish.school_switch.isChecked():
        fish.school_switch.click()
    _pump()
    return fish.school_switch.isChecked()


def test_category_round_trip_keeps_the_committed_fish_value(tmp_path):
    """多分类来回三趟：开关即时写入后保持已提交值，不再次写盘。"""
    from pet.assistant import settings_host

    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        _edit(fish)
        assert fish._dirty is False
        assert fish.unsaved_mark.isHidden()
        assert connection.document["fishSchool"] == {"enabled": True}
        assert len(connection.patches) == 1

        for _round in range(3):
            for category in (settings_host.CATEGORY_MEMORY,
                             settings_host.CATEGORY_MODELS,
                             settings_host.CATEGORY_FISH):
                panel.settings_host.select(category)
                _pump()
            assert fish.school_switch.isChecked() is True, "第 %d 趟回来改动就没了" % _round
            assert fish._dirty is False
            assert fish.unsaved_mark.isHidden()
        assert len(connection.patches) == 1, "切换分类不能重复保存"
    finally:
        panel.close()
        panel.deleteLater()


def test_a_clean_fish_page_still_reloads_from_the_committed_document(tmp_path):
    """没有草稿时，切回来照旧重读（新鲜度这条既有规则不因本次修复被取消）。"""
    from pet.assistant import settings_host

    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        # 外部（另一个窗口）把鱼群打开了
        connection.document["fishSchool"]["enabled"] = True
        connection.revision += 1
        panel.settings_host.select(settings_host.CATEGORY_MEMORY)
        _pump()
        panel.settings_host.select(settings_host.CATEGORY_FISH)
        _pump()
        assert fish.school_switch.isChecked() is True, "干净页应当重读到外部的新值"
        assert fish._dirty is False
    finally:
        panel.close()
        panel.deleteLater()


def test_discard_on_a_clean_fish_page_writes_nothing(tmp_path):
    """即时保存后没有草稿可撤销，清洁状态的撤销入口不写入。"""
    from pet.assistant import settings_host  # noqa: F401

    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        _edit(fish)
        fish.discard_draft()
        _pump()
        assert fish.school_switch.isChecked() is True, "已提交的值不应被撤销"
        assert fish._dirty is False
        assert fish.unsaved_mark.isHidden()
        assert len(connection.patches) == 1
        assert fish.discard_button.isHidden()
    finally:
        panel.close()
        panel.deleteLater()


def test_switching_conversation_keeps_the_committed_fish_value(tmp_path):
    """换会话再回设置：鱼群开关读取已提交值，且不会重复写入。"""
    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        _edit(fish)
        assert len(connection.patches) == 1
        panel.back_to_conversation()
        _pump()
        panel.new_session()
        _pump()
        panel.open_settings()
        _pump()
        fish = _fish(panel)
        assert fish.school_switch.isChecked() is True
        assert fish._dirty is False
        assert fish.unsaved_mark.isHidden()
        assert len(connection.patches) == 1
    finally:
        panel.close()
        panel.deleteLater()


def test_saving_after_round_trips_does_not_write_the_same_value_twice(tmp_path):
    """拨动时立即保存，换页返回后再调用保存不会重复提交。"""
    from pet.assistant import settings_host

    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        _edit(fish)
        panel.settings_host.select(settings_host.CATEGORY_MEMORY)
        _pump()
        panel.settings_host.select(settings_host.CATEGORY_FISH)
        _pump()
        fish.save()
        _pump(10)
        schools = [p for p in connection.patches
                   if (p.get("namespace") or PAGE_MODELS) == PAGE_MODELS]
        assert len(schools) == 1, connection.patches
        assert connection.document["fishSchool"] == {"enabled": True}
        assert fish._dirty is False
        assert fish.unsaved_mark.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
