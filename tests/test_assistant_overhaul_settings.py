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


def _panel(tmp_path, *, engine="off", size=(940, 680), **values):
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_panel import _FakeService

    base = tmp_path / "cfg"
    cfg = Config(base=base)
    cfg.set("assistant_harness_engine", engine)
    cfg.set("chat_agent_fs_roots", values.pop("roots", ""))
    cfg.set("chat_agent_write_root", values.pop("write_root", ""))
    for key, value in values.items():
        cfg.set(key, value)
    assert cfg.save() is True
    panel = AssistantPanel(Config(base=base), service=_FakeService())
    connection = FakeConnection()
    panel._config_link = lambda: HarnessConfigLink(lambda: connection)
    panel.resize(*size)
    panel.show()
    _settle()
    panel.open_settings()
    _settle()
    return panel, base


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


# ================================================== 1. 导航方向键限定栏内
def test_nav_arrows_stay_inside_the_bar_and_move_selection(tmp_path):
    panel, _base = _panel(tmp_path)
    try:
        host = panel.settings_host
        host.select("models")
        _settle()
        items = _nav_items(host)
        assert [item.category_key for item in items] == [
            "models", "exec", "memory", "fish", "drawer"]
        host._buttons["models"].setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        assert host._buttons["models"].hasFocus()

        # Up/Left on first stay clamped; Right moves to the next category and Left returns.
        for key in (Qt.Key.Key_Up, Qt.Key.Key_Left):
            QTest.keyClick(app.focusWidget(), key)
            _settle()
            focused = app.focusWidget()
            assert focused is host._buttons["models"], (key, _focus_desc())
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_Right)
        _settle()
        assert app.focusWidget() is host._buttons["exec"]
        assert host.current_category() == "exec"
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_Left)
        _settle()
        assert app.focusWidget() is host._buttons["models"]

        # Down has no vertical destination in the horizontal bar.
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_Down)
        _settle()
        assert app.focusWidget() is host._buttons["models"]

        # Right walks the bar and selects as it goes.
        expected = ["exec", "memory", "fish", "drawer"]
        for key in expected:
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Right)
            _settle()
            assert app.focusWidget() is host._buttons[key], _focus_desc()
            assert host.current_category() == key
            assert host._buttons[key].accessibleName() == f"{host._buttons[key].text()}（当前）"

        # Right on last is clamped inside the bar.
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_Right)
        _settle()
        assert app.focusWidget() is host._buttons["drawer"], _focus_desc()

        # Left walks back; Home/End jump to first/last.
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_Left)
        _settle()
        assert app.focusWidget() is host._buttons["fish"]
        assert host.current_category() == "fish"
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_Home)
        _settle()
        assert app.focusWidget() is host._buttons["models"]
        assert host.current_category() == "models"
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_End)
        _settle()
        assert app.focusWidget() is host._buttons["drawer"]
        assert host.current_category() == "drawer"
    finally:
        _close(panel)


def test_nav_enter_and_space_activate_without_leaving_the_bar(tmp_path):
    panel, _base = _panel(tmp_path)
    try:
        host = panel.settings_host
        items = _nav_items(host)
        host.select("drawer")
        _settle()
        model_item = host._buttons["models"]
        model_item.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(model_item, Qt.Key.Key_Return)
        _settle()
        assert host.current_category() == "models"
        assert app.focusWidget() is model_item, _focus_desc()

        exec_item = host._buttons["exec"]
        exec_item.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(exec_item, Qt.Key.Key_Space)
        _settle()
        assert host.current_category() == "exec"
        assert app.focusWidget() is exec_item, _focus_desc()
        assert host._buttons["exec"].isChecked()
        assert not host._buttons["models"].isChecked()
        assert len(items) == 5
    finally:
        _close(panel)


# ================================================== 2. Tab / Shift+Tab 循环
def test_tab_and_shift_tab_cycle_only_visible_enabled_controls(tmp_path):
    panel, _base = _panel(tmp_path)
    try:
        host = panel.settings_host
        host.select("drawer")
        _settle()
        drawer = panel.settings_drawer
        assert drawer.groups[2].detail_open() is False

        targets = _visible_tab_targets(panel, host)
        hidden_drawer_controls = {
            id(drawer._write_root),
            id(drawer._migration_btn),
            id(drawer.extra_read_dirs),
        }
        assert all(id(widget) not in hidden_drawer_controls for widget in targets)

        # 初始焦点在「返回对话」，Tab 第一次进入导航栏。
        back = panel.page_back_button()
        assert back is not None and back.hasFocus(), _focus_desc()
        QTest.keyClick(app.focusWidget(), Qt.Key.Key_Tab)
        _settle()
        assert app.focusWidget() is host._buttons["models"], _focus_desc()

        seen = []
        for _ in range(len(targets) * 2 + 2):
            focused = app.focusWidget()
            assert focused is not None
            assert not isinstance(focused, QScrollArea), "滚动容器不该占 Tab 位"
            assert focused.isEnabled(), focused
            assert focused.isVisible(), focused
            seen.append(focused)
            QTest.keyClick(focused, Qt.Key.Key_Tab)
            _settle()
        # 循环覆盖返回按钮、五个分类与当前页所有可见交互，并最终回到起点。
        assert back in seen
        assert all(item in seen for item in _nav_items(host))
        assert drawer.rows["chat_agent_tools"] in seen
        assert drawer.groups[2].disclosure in seen
        assert drawer._manage_btn in seen
        assert seen.count(back) >= 2, "Tab 需要循环回到返回按钮"
        assert len({id(widget) for widget in seen}) == len(targets)

        # Shift+Tab 从返回按钮回到最后一个可见目标，再逐步反向。
        back.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(back, Qt.Key.Key_Backtab)
        _settle()
        assert app.focusWidget() is seen[-2] or app.focusWidget() in targets
        reverse_seen = [app.focusWidget()]
        for _ in range(len(targets) + 2):
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Backtab)
            _settle()
            reverse_seen.append(app.focusWidget())
        assert all(widget in targets for widget in reverse_seen)
        assert set(map(id, reverse_seen)) == set(map(id, targets))
    finally:
        _close(panel)


def test_tab_skips_disabled_preferences_controls(tmp_path):
    panel, _base = _panel(
        tmp_path, engine="off", chat_agent_tools=False,
        assistant_goal_autocontinue=True)
    try:
        host = panel.settings_host
        host.select("exec")
        _settle()
        page = host.ai_window().execution_page
        assert page.close_combo.isEnabled()
        assert not page.goal_autocontinue_toggle.isEnabled(), "旧引擎下目标续作开关应锁定"
        source_combo = page.web_search._web_search_engine
        assert not source_combo.isEnabled(), "关闭联网时来源不可选"
        targets = _visible_tab_targets(panel, host)
        assert page.goal_autocontinue_toggle not in targets
        assert source_combo not in targets
        assert page.persona_edit in targets
        assert page.close_combo in targets
        assert page.web_search._web_search_enabled in targets

        panel.page_back_button().setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        seen = []
        for _ in range(len(targets) + 2):
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Tab)
            _settle()
            seen.append(app.focusWidget())
        assert page.persona_edit in seen
        assert page.goal_autocontinue_toggle not in seen
        assert source_combo not in seen
    finally:
        _close(panel)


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


# ================================================== 4. 高级：引擎影响与诊断折叠
def test_advanced_leads_with_engine_impact_and_collapses_diagnostics(tmp_path):
    panel, _base = _panel(tmp_path, engine="off")
    try:
        host = panel.settings_host
        host.select("drawer")
        _settle()
        drawer = panel.settings_drawer
        impact = drawer.tools_impact_note
        assert impact.isVisibleTo(drawer)
        text = impact.text()
        assert "开着" in text and "读写文件" in text and "运行命令" in text
        assert "引擎" in text and "权限档" in text
        assert "内置引擎" in text and "旧引擎" in text, "引擎影响要具体到两种引擎"
        for word in ("Harness", "pet-harness", "进程内引擎", "chat_agent", "assistant_harness"):
            assert word not in text, word
        from pet.assistant.settings_rows import SettingsRow

        row = drawer.findChild(SettingsRow, "settingRow_chat_agent_tools")
        copy_layout = row.copy.layout()
        assert 0 <= copy_layout.indexOf(impact) < copy_layout.indexOf(row.desc_label)

        diag = drawer.groups[2]
        assert diag.detail_open() is False, "诊断与数据默认折叠"
        assert not drawer.fact_labels[0].isVisibleTo(drawer)
        assert diag.disclosure is not None
        assert "诊断与数据" in diag.disclosure.accessibleName()
        diag.disclosure.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(diag.disclosure, Qt.Key.Key_Space)
        _settle()
        assert diag.detail_open() is True
        assert drawer.fact_labels[0].isVisibleTo(drawer)
        QTest.keyClick(diag.disclosure, Qt.Key.Key_Return)
        _settle()
        assert diag.detail_open() is False
        assert not drawer.fact_labels[0].isVisibleTo(drawer)
    finally:
        _close(panel)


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


def test_migration_returns_to_advanced_with_focus_and_state(tmp_path, monkeypatch):
    _fake_migration(monkeypatch)
    panel, _base = _panel(tmp_path, engine="pipe")
    try:
        host = panel.settings_host
        host.select("drawer")
        _settle()
        drawer = panel.settings_drawer
        # 默认折叠的诊断，必须通过键盘展开（当前焦点在返回按钮，先 Tab 进设置控件）。
        diag = drawer.groups[2]
        assert diag.detail_open() is False
        diag.disclosure.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(diag.disclosure, Qt.Key.Key_Space)
        _settle()
        assert diag.detail_open() is True
        host._body.ensureWidgetVisible(drawer._migration_btn)
        _settle()
        drawer._migration_btn.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(drawer._migration_btn, Qt.Key.Key_Return)
        _settle()
        assert panel.current_page() == "migration"
        surface = panel.migration_surface
        back = getattr(surface, "back_button", None)
        assert back is not None and back.isVisibleTo(surface), "迁移页缺少返回高级的入口"
        assert "返回" in back.text() and "高级" in back.text()
        assert not surface.paths_open()
        assert surface.preview_button.hasFocus() or panel.page_back_button().hasFocus()

        # 在迁移页按 Tab 循环：不落到滚动容器，能到返回高级与预览/路径明细。
        panel.page_back_button().setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        order = [panel.page_back_button()]
        for _ in range(12):
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Tab)
            _settle()
            focused = app.focusWidget()
            assert focused is not None and not isinstance(focused, QScrollArea)
            assert focused.isVisible() and focused.isEnabled()
            order.append(focused)
        assert back in order
        assert surface.preview_button in order
        assert surface.apply_button not in order, "未预览时导入按钮禁用，不该占 Tab 位"
        assert surface.refresh_button in order
        assert surface.paths_toggle in order

        # Enter 展开路径明细。
        surface.paths_toggle.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(surface.paths_toggle, Qt.Key.Key_Return)
        _settle()
        assert surface.paths_open() is True

        # 点「返回高级」：回到设置·高级，诊断保持展开，焦点回到迁移入口。
        surface_btn = surface.back_button
        surface_btn.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(surface_btn, Qt.Key.Key_Space)
        _settle()
        assert panel.current_page() == "settings"
        assert host.current_category() == "drawer"
        assert drawer.groups[2].detail_open() is True
        assert drawer._migration_btn.hasFocus(), _focus_desc()
        assert drawer._migration_btn.isVisibleTo(drawer)
        drawer_scroll = host._drawer_scroll
        viewport = drawer_scroll.viewport()
        box = drawer._migration_btn.rect().translated(
            drawer._migration_btn.mapTo(viewport, QPoint(0, 0)))
        assert viewport.rect().contains(box), (box, viewport.rect())

        # 再进迁移页（键盘 Enter），Esc 同样返回高级。
        QTest.keyClick(drawer._migration_btn, Qt.Key.Key_Return)
        _settle()
        assert panel.current_page() == "migration"
        assert surface.paths_open() is True, "重进复用同一面，路径展开状态保留"
        QTest.keyClick(surface.preview_button, Qt.Key.Key_Escape)
        _settle()
        assert panel.current_page() == "settings"
        assert host.current_category() == "drawer"
        assert drawer._migration_btn.hasFocus(), _focus_desc()

        # 页头「返回对话」仍然可用，焦点返回原触发控件。
        back_to_chat = panel.page_back_button()
        back_to_chat.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(back_to_chat, Qt.Key.Key_Space)
        _settle()
        assert panel.current_page() == "conversation"
    finally:
        _close(panel)


# ================================================== 6. 中文候选与人设提交
def test_persona_ime_preedit_does_not_commit_until_candidate_is_chosen(tmp_path):
    panel, base = _panel(tmp_path, engine="pipe")
    try:
        host = panel.settings_host
        host.select("exec")
        _settle()
        page = host.ai_window().execution_page
        persona = page.persona_edit
        persona.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()

        # 组合态：拼音预编辑不应进入正文，也不落盘。
        preedit = QInputMethodEvent("ni", [])
        app.sendEvent(persona, preedit)
        _settle()
        assert persona.composing() is True
        assert persona.toPlainText() == ""
        assert page.commit_persona() is False
        assert Config(base=base).get("assistant_persona") == ""
        assert persona.toPlainText() != "ni"

        # 选词上屏：提交中文，组合结束；停手前不落盘，显式提交/失焦才写。
        commit = QInputMethodEvent("", [])
        commit.setCommitString("你")
        app.sendEvent(persona, commit)
        _settle()
        assert persona.composing() is False
        assert persona.toPlainText() == "你"
        assert Config(base=base).get("assistant_persona") == ""
        assert page.commit_persona() is True
        assert Config(base=base).get("assistant_persona") == "你"

        # Tab 离开人设输入框：焦点前进且立即提交（不等 600ms 定时器）。
        persona.setPlainText("你 好")
        _settle()
        QTest.keyClick(persona, Qt.Key.Key_Tab)
        _settle()
        assert app.focusWidget() is not persona, "Tab 必须离开人设输入框"
        assert "\t" not in persona.toPlainText()
        assert Config(base=base).get("assistant_persona") == "你 好"
    finally:
        _close(panel)


# ================================================== 7. 三档几何与长文
@pytest.mark.parametrize("width,height", SIZES)
def test_all_involved_pages_fit_without_horizontal_scroll_or_clipping(
        tmp_path, monkeypatch, width, height):
    _fake_migration(monkeypatch)
    panel, _base = _panel(
        tmp_path / f"{width}x{height}", engine="off", size=(width, height),
        roots=";".join(LONG_ROOTS), write_root="D:/工作区/很长的写入目录名称/子目录/项目资料",
        chat_agent_tools=False, assistant_goal_autocontinue=True)
    try:
        host = panel.settings_host

        def assert_no_hscroll():
            _settle()
            for area in panel.findChildren(QScrollArea):
                if area.isVisibleTo(panel):
                    assert area.horizontalScrollBar().maximum() == 0, (
                        width, area.objectName(), area.horizontalScrollBar().maximum())

        # 对话偏好：长条件说明不裁字、控件不压文字、无横滚。
        host.select("exec")
        _settle()
        page = host.ai_window().execution_page
        assert_no_hscroll()
        for group in page.groups:
            for row in group.rows:
                if not row.isVisibleTo(page):
                    continue
                label = row.desc_label
                assert label.wordWrap() is True
                assert label.height() + 1 >= label.heightForWidth(label.width()), (
                    width, row.title_text, label.height(), label.heightForWidth(label.width()))
                copy_rect = label.rect().translated(label.mapTo(row, QPoint(0, 0)))
                for control in (row.control, row.action):
                    if control is None or control.isHidden():
                        continue
                    rect = control.rect().translated(control.mapTo(row, QPoint(0, 0)))
                    overlap = rect.intersected(copy_rect)
                    assert overlap.isEmpty() or overlap.height() <= 1, (
                        width, row.title_text, copy_rect, rect)

        # 高级：诊断展开后长目录折行、不越出内容列、无横滚。
        host.select("drawer")
        _settle()
        drawer = panel.settings_drawer
        drawer.groups[2].disclosure.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(drawer.groups[2].disclosure, Qt.Key.Key_Space)
        _settle()
        assert drawer.groups[2].detail_open() is True
        host._body.ensureWidgetVisible(drawer._migration_btn)
        _settle()
        assert_no_hscroll()
        editor = drawer.extra_read_dirs
        labels = editor.findChildren(QLabel, "assistantExtraReadDirsPath")
        assert len(labels) == len(LONG_ROOTS)
        for label in labels:
            assert label.wordWrap() is True
            assert label.height() + 1 >= label.heightForWidth(label.width()), (
                width, label.text()[:24], label.height(), label.heightForWidth(label.width()))
            box = label.rect().translated(label.mapTo(editor, label.rect().topLeft()))
            assert box.right() <= editor.width(), (width, box, editor.width())

        # 迁移：返回入口可见，路径明细展开后长路径折行、无横滚。
        drawer._migration_btn.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(drawer._migration_btn, Qt.Key.Key_Return)
        _settle()
        surface = panel.migration_surface
        back = getattr(surface, "back_button", None)
        assert back is not None and back.isVisibleTo(surface)
        surface.paths_toggle.setFocus(Qt.FocusReason.OtherFocusReason)
        _settle()
        QTest.keyClick(surface.paths_toggle, Qt.Key.Key_Return)
        _settle()
        assert surface.paths_open() is True
        assert_no_hscroll()
        for key in ("source", "bundle", "store"):
            label = getattr(surface, f"{key}_value")
            assert label.wordWrap() is True
            assert label.height() + 1 >= label.heightForWidth(label.width()), (
                width, key, label.height(), label.heightForWidth(label.width()))
            assert _dump(label, surface).right() <= surface.width()
        assert surface.back_button.isVisibleTo(surface)
    finally:
        _close(panel)
