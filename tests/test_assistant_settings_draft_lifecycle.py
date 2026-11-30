# -*- coding: utf-8 -*-
"""设置页草稿归属：换分类 / 换会话 / 关掉设置页都不许替用户撤销草稿（2026-11-23）。

用户口径（`D:/dsh-pet-4.5/evidence/45/USER-EXPERIENCE-AUDIT-2026-11-23.md` §2 P0）：
鱼群页改完没保存，点左列「记忆」看一眼再点回「鱼群」，改动**无声消失**，连「有未保存
的改动」那行字也一起消失——比"没保存"更坏的是"没保存还告诉你没改动"。

这一份钉四件事：

1. 草稿归控件所有：换分类来回（多趟）之后，开关/角色/上限还是用户改过的值，
   `_dirty` 与未保存标记仍在，且**一个字节都没写盘**；
2. 没有草稿的页照旧"切回来重读一次"（记忆页与鱼群页共用 `_RELOAD_ATTR`，
   新鲜度这条规则不能因为本次修复被取消）；
3. 「撤销改动」是**唯一的**丢弃入口，点了才回到已提交值；
4. 换会话再回来（`new_session` → `open_settings`）草稿还在；「有未保存的改动」这行字
   在整段旅程里一直可见（这就是关窗/重启前用户能看到的提示）。
"""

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
    for _ in range(times):
        app.processEvents()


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
    """一次真实的用户改动：打开鱼群开关 + 把角色停用（两个控件、两处草稿）。"""
    if not fish.school_switch.isChecked():
        fish.school_switch.click()
    row = fish.role_rows[0]
    if row.enabled_switch.isChecked():
        row.enabled_switch.click()
    _pump()
    return fish.school_switch.isChecked(), row.enabled_switch.isChecked()


def test_category_round_trip_keeps_the_unsaved_fish_draft(tmp_path):
    """多分类来回三趟：改动、dirty、未保存标记全在，且一次都没写盘。"""
    from pet.assistant import settings_host

    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        _edit(fish)
        assert fish._dirty is True
        assert not fish.unsaved_mark.isHidden(), "改动之后未保存标记必须可见"

        for _round in range(3):
            for category in (settings_host.CATEGORY_MEMORY,
                             settings_host.CATEGORY_MODELS,
                             settings_host.CATEGORY_FISH):
                panel.settings_host.select(category)
                _pump()
            assert fish.school_switch.isChecked() is True, "第 %d 趟回来改动就没了" % _round
            assert fish.role_rows[0].enabled_switch.isChecked() is False
            assert fish._dirty is True
            assert not fish.unsaved_mark.isHidden()
        assert connection.patches == [], "改变分类不许替用户保存"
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


def test_discard_is_the_only_way_back_and_it_says_so(tmp_path):
    """「撤销改动」把草稿丢回已提交值；不点它就一直留着。"""
    from pet.assistant import settings_host  # noqa: F401

    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        _edit(fish)
        fish.discard_draft()
        _pump()
        assert fish.school_switch.isChecked() is False, "撤销后回到已提交值"
        assert fish.role_rows[0].enabled_switch.isChecked() is True
        assert fish._dirty is False
        assert fish.unsaved_mark.isHidden()
        assert connection.patches == [], "撤销只是丢草稿，不是写盘"
        assert settings_copy.FISH_DISCARD == fish.discard_button.text()
    finally:
        panel.close()
        panel.deleteLater()


def test_switching_conversation_keeps_the_draft_and_writes_nothing(tmp_path):
    """换会话（新建对话）再回设置：草稿还在，仍然一个字节都没写。"""
    panel, connection = _panel(tmp_path)
    try:
        fish = _fish(panel)
        _edit(fish)
        panel.back_to_conversation()
        _pump()
        panel.new_session()
        _pump()
        panel.open_settings()
        _pump()
        fish = _fish(panel)
        assert fish.school_switch.isChecked() is True
        assert fish.role_rows[0].enabled_switch.isChecked() is False
        assert fish._dirty is True
        assert not fish.unsaved_mark.isHidden(), "换会话之后用户仍要看得见「有未保存的改动」"
        assert connection.patches == []
    finally:
        panel.close()
        panel.deleteLater()


def test_saving_after_round_trips_writes_exactly_once(tmp_path):
    """草稿留着 → 保存 → 只写一次，且写的就是用户改过的值（不造第二个 writer）。"""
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
        assert connection.document["fishSchool"]["enabled"] is True
        assert connection.document["fishSchool"]["roles"][0]["enabled"] is False
        assert fish._dirty is False
        assert fish.unsaved_mark.isHidden()
    finally:
        panel.close()
        panel.deleteLater()
