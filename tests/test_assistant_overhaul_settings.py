# -*- coding: utf-8 -*-
"""UI 专项 S 批次（设置宿主 / 对话偏好 / 高级与诊断 / 迁移）行为与键盘回归。

判据：

1. 设置导航方向键限定在栏内（不把焦点送去关闭键、滚动区或正文），↑↓ 换项并同步选中，
   Enter/Space 激活当前项，Home/End 到首尾；
2. Tab / Shift+Tab 只在当前可见交互控件间循环（含返回按钮与导航），跳过隐藏/禁用控件与
   滚动容器，方向键不会把焦点带出导航栏；
3. 对话偏好按「联网 / 窗口与任务 / 人设」三组；长说明与窄窗不裁字、不横滚，禁用原因可见；
4. 高级页把「允许助手动手」开着时对引擎/权限档的影响放在说明之前；诊断与数据默认折叠，
   Enter/Space 可展开并显示当前引擎适用事实；切换引擎读回不展开、不改写权限键；
5. 迁移页可从高级返回（按钮与 Esc），返回到高级页后迁移入口恢复焦点并保持诊断展开；
   路径明细默认折叠，长路径折行不横滚；
6. 人设输入框在中文候选组合期间不落盘、不吞字，Tab 离开输入框立即提交；
7. 860×580 / 940×680 / 1440×900 三档下涉及页面无横向滚动、无遮挡与裁切。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QInputMethodEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QLabel,
    QScrollArea,
    QWidget,
)

from pet.assistant import settings as settings_mod  # noqa: E402
from pet.assistant import settings_copy  # noqa: E402
from pet.assistant.execution_page import ExecutionPage  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

SIZES = ((860, 580), (940, 680), (1440, 900))
LONG_ROOTS = (
    "C:/Users/me/Documents/Projects/very_long_directory_name_for_extra_read_"
    "dirs_wrapping_test/" + "nested/" * 4 + "x" * 72,
    "D:/数据/科研实训/2026年冬季学期/非常长的目录名称用于验证折行与滚动条/"
    + "子目录/" + "y" * 56,
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    from pet.assistant import ai_settings_entry, fish_settings
    from pet.assistant.ai_settings_client import ProbeResult

    monkeypatch.setattr(ai_settings_entry, "connection_probe",
                        lambda target: ProbeResult(False, "network_error", "离线"))


def _settle(rounds=6):
    for _ in range(rounds):
        app.processEvents()


def _config(base, **values):
    cfg = Config(base=base)
    for key, value in values.items():
        cfg.set(key, value)
    assert cfg.save() is True
    return Config(base=base)


def _close(panel):
    from tests.test_assistant_panel import _pump_deferred

    panel.close()
    panel.deleteLater()
    _pump_deferred()
    _settle()


def _nav_items(host):
    return list(host.nav.findChildren(QAbstractButton, "assistant-settings-nav-item"))


def _focus_desc():
    widget = app.focusWidget()
    if widget is None:
        return None
    return (type(widget).__name__, widget.objectName(), widget.accessibleName())


def _dump(widget, root):
    return widget.rect().translated(widget.mapTo(root, QPoint(0, 0)))


def _visible_tab_targets(panel, host):
    from pet.assistant.settings_host import _is_tab_target

    targets = []
    exclusive: set[int] = set()
    for widget in [panel.page_back_button(), *host._buttons.values()]:
        if widget is not None and _is_tab_target(widget, scope=None):
            targets.append(widget)
    if host._back.isVisibleTo(host):
        targets.append(host._back)
    for widget in host.findChildren(QWidget):
        if not _is_tab_target(widget, scope=host) or widget in targets:
            continue
        if isinstance(widget, QAbstractButton) and widget.autoExclusive():
            group = id(widget.parentWidget())
            if group in exclusive:
                continue
            exclusive.add(group)
        targets.append(widget)
    return targets


# ================================================== 3. 对话偏好三组
def test_conversation_preferences_group_by_web_window_tasks_persona(tmp_path):
    cfg = _config(tmp_path / "cfg", assistant_harness_engine="pipe")
    page = ExecutionPage(cfg)
    page.resize(720, 680)
    page.show()
    _settle()
    try:
        assert [group.title_text for group in page.groups] == [
            settings_copy.EXEC_GROUP_WEB,
            settings_copy.EXEC_GROUP_WINDOW,
            settings_copy.EXEC_GROUP_PERSONA,
        ]
        assert [group.title_text for group in page.groups] == ["联网", "窗口与任务", "人设"]
        assert [len(group.rows) for group in page.groups] == [2, 3, 1]
        titles = [[row.title_text for row in group.rows] for group in page.groups]
        assert titles[0] == [settings_copy.EXEC_WEB_TITLE, settings_copy.EXEC_SEARCH_SOURCE_TITLE]
        assert titles[1][0] == settings_copy.EXEC_CLOSE_TITLE
        assert titles[2] == [settings_copy.EXEC_PERSONA_TITLE]
        assert page.persona_edit.tabChangesFocus() is True
        assert page.persona_edit.accessibleName() == settings_copy.EXEC_PERSONA_TITLE
    finally:
        page.deleteLater()
        _settle()


def test_diagnostics_stay_collapsed_across_engine_readback(tmp_path):
    from pet.assistant.settings import AssistantSettingsDrawer

    base = tmp_path / "cfg"
    cfg = _config(base, assistant_harness_engine="off",
                  chat_agent_tool_rounds=12)
    drawer = AssistantSettingsDrawer(cfg)
    drawer.resize(720, 900)
    drawer.show()
    _settle()
    try:
        diag = drawer.groups[2]
        assert diag.detail_open() is False
        cfg2 = Config(base=base)
        cfg2.set("assistant_harness_engine", "pipe")
        assert cfg2.save() is True
        drawer.config = Config(base=base)
        drawer.refresh()
        _settle()
        assert diag.detail_open() is False, "刷新读回不应自动展开诊断"
        assert not drawer.fact_labels[0].isVisibleTo(drawer)
        diag.set_detail_open(True)
        _settle()
        assert drawer.fact_labels[0].text() == "执行引擎：内置"
        assert drawer.fact_labels[0].isVisibleTo(drawer)
        assert drawer.fact_labels[1].isVisibleTo(drawer)
        assert not drawer.fact_labels[3].isVisibleTo(drawer), "内置引擎不显示旧引擎轮数"
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer)
    finally:
        drawer.close()
        drawer.deleteLater()
        _settle()


# ================================================== 5. 迁移可返回
def _fake_migration(monkeypatch):
    from pet.assistant import harness_import as import_mod

    class _Runner:
        def __init__(self):
            self.calls = []

        def __call__(self, config, *, apply=False, progress=None, assistant=None, **_kw):
            self.calls.append(bool(apply))
            if progress is not None:
                progress("plan")
            counts = {
                "session": {"files": 2, "imported": 2, "messages": 6},
                "journal": {"turns": 3, "imported": 3, "events": 21},
                "job": {"files": 1, "imported": 1, "rows": 2},
                "wire": {"mint": 5, "blocked": 2}, "unmappedFacts": 7,
            }
            return import_mod.MigrationReport(
                ok=True, applied=bool(apply), source_root="D:/旧数据",
                bundle_dir="D:/导入束", steps=("plan", "build", "verify", "import"),
                plan={"bundleId": "sha256:" + "0" * 64, "counts": counts},
                rejects=(), errors=(), elapsed_ms=8)

    runner = _Runner()
    monkeypatch.setattr(import_mod, "run", runner)
    monkeypatch.setattr(import_mod, "service_running", lambda _cfg: "")
    monkeypatch.setattr(import_mod, "default_source", lambda _cfg: Path(
        "D:/工作区/科研实训/2026年冬季学期/很长的旧数据目录名称用于验证折行/" + "nested/" * 3
        + "source-" + "s" * 48))
    monkeypatch.setattr(import_mod, "default_bundle", lambda _cfg: Path(
        "D:/工作区/科研实训/2026年冬季学期/很长的导入束目录名称用于验证折行/" + "bundles/" * 2
        + "bundle-" + "b" * 48))
    monkeypatch.setattr(import_mod, "harness_store", lambda _cfg: Path(
        "D:/工作区/科研实训/2026年冬季学期/很长的执行引擎数据库目录名称用于验证折行/"
        + "store/" * 2 + "store-" + "t" * 48))
    return runner
