# -*- coding: utf-8 -*-
"""UI 专项 S6：高级页「允许助手动手」影响、诊断与目录按引擎分开。

判据分五组：

1. 「允许助手动手」先说开着的影响与引擎/权限档适用范围，原有关掉说明保留；
2. 诊断事实按作用域标记（通用 / 内置引擎 / 旧引擎），页面按当前引擎只展示适用项；
   额外可读目录与旧引擎写入目录只在旧引擎下出现，迁移入口两种引擎都保留；
3. 引擎切换后刷新读回，不新增权限写口，三个已移除的权限键不被任何页面操作改写；
4. 依赖、重启提示、即时写入与写失败回退沿用现行逻辑；
5. 额外可读目录长路径在 860 窄档下折行、不撑出横向滚动条，文本可选中且可看全。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from pet.assistant import settings_copy  # noqa: E402
from pet.assistant.settings_rows import SettingsRow  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

SIZES = ((860, 580), (940, 680), (1440, 900))
REMOVED_CONTROLS = (
    "chat_agent_exec_trust_mode",
    "chat_agent_write_enabled",
    "chat_agent_exec",
)


def _settle() -> None:
    for _ in range(5):
        app.processEvents()


def _config(base, *, engine="off", roots="", write_root=""):
    cfg = Config(base=base)
    cfg.set("assistant_harness_engine", engine)
    cfg.set("chat_agent_fs_roots", roots)
    cfg.set("chat_agent_write_root", write_root)
    assert cfg.save() is True
    return Config(base=base)


def _drawer(config, *, size=(720, 900)):
    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(config)
    drawer.resize(*size)
    drawer.show()
    drawer.groups[2].set_detail_open(True)
    _settle()
    return drawer


def _close_drawer(drawer) -> None:
    drawer.close()
    drawer.deleteLater()
    _settle()


def _panel(tmp_path, *, engine="off", roots="", write_root="", size=(860, 580)):
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import PAGE_SETTINGS, AssistantPanel
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    config = _config(tmp_path / "panel-cfg", engine=engine, roots=roots,
                     write_root=write_root)
    panel = AssistantPanel(config, service=_FakeService())
    connection = FakeConnection()
    panel._config_link = lambda: HarnessConfigLink(lambda: connection)
    panel.resize(*size)
    panel.show()
    _settle()
    panel.open_settings()
    _settle()
    assert panel.current_page() == PAGE_SETTINGS
    panel.settings_host.select("drawer")
    _settle()
    panel.settings_drawer.groups[2].set_detail_open(True)
    _settle()
    return panel, _pump_deferred


def _visible(widget, drawer) -> bool:
    return bool(widget.isVisibleTo(drawer))


def _disk_values(base, keys):
    fresh = Config(base=base)
    return {key: fresh.get(key) for key in keys}


# ================================================== 1. 允许动手：影响在先
def test_tools_gate_leads_with_allow_impact_before_the_existing_off_copy(tmp_path):
    drawer = _drawer(_config(tmp_path / "cfg"))
    try:
        row = drawer.findChild(SettingsRow, "settingRow_chat_agent_tools")
        impact = getattr(drawer, "tools_impact_note", None)
        assert impact is not None, "「允许助手动手」没有先说开着的影响"
        assert impact.text(), impact.text()
        assert _visible(impact, drawer)
        assert "开着" in impact.text()
        assert "读写文件" in impact.text() and "运行命令" in impact.text()
        assert "引擎" in impact.text() and "权限档" in impact.text()
        for word in ("Harness", "pet-harness", "进程内引擎", "chat_agent", "assistant_harness"):
            assert word not in impact.text(), word
        copy_layout = row.copy.layout()
        assert 0 <= copy_layout.indexOf(impact) < copy_layout.indexOf(row.desc_label), (
            "开着的影响必须排在原有关掉说明之前")
        assert row.desc_label.text() == settings_copy.ADVANCED_TOOLS_GATE_DESC
        assert impact.text() in row.accessibleDescription()
        assert settings_copy.ADVANCED_TOOLS_GATE_DESC in row.accessibleDescription()
    finally:
        _close_drawer(drawer)


def test_allow_impact_stays_visible_in_both_engine_modes(tmp_path):
    for engine in ("off", "pipe"):
        drawer = _drawer(_config(tmp_path / f"cfg-{engine}", engine=engine))
        try:
            impact = drawer.tools_impact_note
            assert _visible(impact, drawer), engine
            assert impact.text()
            assert drawer.rows["chat_agent_tools"].isVisibleTo(drawer), engine
        finally:
            _close_drawer(drawer)


# ================================================== 2. 事实作用域与页面按引擎分开
def test_diagnostic_facts_expose_engine_scope_metadata(tmp_path):
    from pet.assistant import settings_diagnostics

    FACT_BOTH = getattr(settings_diagnostics, "FACT_BOTH", "both")
    FACT_BUILTIN = getattr(settings_diagnostics, "FACT_BUILTIN", "builtin")
    FACT_LEGACY = getattr(settings_diagnostics, "FACT_LEGACY", "legacy")
    assert hasattr(settings_diagnostics, "scoped_facts"), "诊断事实缺少作用域标记"
    expected_scopes = (
        FACT_BOTH, FACT_BUILTIN, FACT_BUILTIN, FACT_LEGACY, FACT_LEGACY,
        FACT_BOTH, FACT_BOTH,
    )
    for engine, built_in in (("off", False), ("pipe", True), ("stdio", True)):
        cfg = _config(tmp_path / f"cfg-{engine}", engine=engine)
        scoped = settings_diagnostics.scoped_facts(cfg)
        assert len(scoped) == 7
        assert tuple(item.scope for item in scoped) == expected_scopes
        assert tuple(item.text for item in scoped) == settings_diagnostics.facts(cfg)
        assert settings_diagnostics.uses_builtin_engine(cfg) is built_in
        assert settings_diagnostics.uses_legacy_engine(cfg) is (not built_in)


def test_page_shows_only_the_current_engine_diagnostics(tmp_path):
    cfg = _config(tmp_path / "cfg", engine="pipe")
    drawer = _drawer(cfg)
    try:
        facts = drawer.fact_labels
        assert facts[0].isVisibleTo(drawer) and "内置" in facts[0].text()
        assert facts[1].isVisibleTo(drawer) and facts[2].isVisibleTo(drawer), "内置事实要显示"
        assert not facts[3].isVisibleTo(drawer), "旧引擎轮数上限不该出现在内置引擎诊断里"
        assert not facts[4].isVisibleTo(drawer), "旧引擎额外目录事实不该出现在内置引擎诊断里"
        assert facts[5].isVisibleTo(drawer) and facts[6].isVisibleTo(drawer), "通用事实要显示"
        assert drawer.diag_builtin_heading.isVisibleTo(drawer)
        assert not drawer.diag_legacy_heading.isVisibleTo(drawer)
        assert drawer.diag_shared_heading.isVisibleTo(drawer)
        assert not drawer.extra_read_dirs.isVisibleTo(drawer)
        assert not drawer.rows["chat_agent_write_root"].isVisibleTo(drawer)
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer)

        cfg.set("assistant_harness_engine", "off")
        assert cfg.save() is True
        drawer.refresh()
        _settle()
        assert facts[0].isVisibleTo(drawer) and "旧引擎" in facts[0].text()
        assert not facts[1].isVisibleTo(drawer) and not facts[2].isVisibleTo(drawer)
        assert facts[3].isVisibleTo(drawer) and facts[4].isVisibleTo(drawer)
        assert facts[5].isVisibleTo(drawer) and facts[6].isVisibleTo(drawer)
        assert not drawer.diag_builtin_heading.isVisibleTo(drawer)
        assert drawer.diag_legacy_heading.isVisibleTo(drawer)
        assert drawer.extra_read_dirs.isVisibleTo(drawer)
        assert drawer.rows["chat_agent_write_root"].isVisibleTo(drawer)
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer)
    finally:
        _close_drawer(drawer)


def test_extra_dirs_and_write_root_obey_legacy_engine_scope(tmp_path):
    from pet.assistant import extra_read_dirs

    off = _config(tmp_path / "off", engine="off", roots="D:/one;D:/two")
    pipe = _config(tmp_path / "pipe", engine="pipe", roots="D:/one;D:/two")
    assert extra_read_dirs.engine_applies(off) is True
    assert extra_read_dirs.engine_applies(pipe) is False

    drawer = _drawer(pipe)
    try:
        assert not drawer.extra_read_dirs.isVisibleTo(drawer)
        assert not drawer.rows["chat_agent_write_root"].isVisibleTo(drawer)
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer)
        # 行对象与定位点保留，切回旧引擎能直接恢复
        assert "chat_agent_write_root" in drawer.rows
        assert drawer.findChild(QWidget, "assistantMigrationBtn") is not None
    finally:
        _close_drawer(drawer)


def test_engine_switch_reads_back_without_touching_permission_keys(tmp_path):
    base = tmp_path / "cfg"
    long_root = "D:/" + "x" * 90 + "/nested"
    cfg = _config(base, engine="off", roots=long_root, write_root="D:/write-root")
    protected = (*REMOVED_CONTROLS, "assistant_harness_approval",
                 "assistant_harness_exec_tier", "chat_agent_write_trust_mode")
    cfg.set("chat_agent_write_enabled", False)
    cfg.set("chat_agent_exec", False)
    cfg.set("chat_agent_exec_trust_mode", "always")
    cfg.set("assistant_harness_approval", "deny")
    cfg.set("assistant_harness_exec_tier", "read-only")
    cfg.set("chat_agent_write_trust_mode", "confirm")
    assert cfg.save() is True
    before = {key: cfg.get(key) for key in protected}

    drawer = _drawer(cfg)
    emitted: list = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    try:
        # 旧引擎：旧引擎事实、目录编辑与写入目录都可见
        assert drawer.fact_labels[3].isVisibleTo(drawer)
        assert drawer.extra_read_dirs.isVisibleTo(drawer)
        assert drawer.rows["chat_agent_write_root"].text() == "D:/write-root"
        assert drawer.extra_read_dirs.roots() == [long_root]
        assert drawer.diag_legacy_heading.isVisibleTo(drawer)

        # 切到内置引擎并读回：新对象按盘上值重建，刷新本身不写盘、不发已保存
        cfg = _config(base, engine="pipe", roots=long_root, write_root="D:/write-root")
        cfg.set("chat_agent_write_enabled", False)
        cfg.set("chat_agent_exec", False)
        cfg.set("chat_agent_exec_trust_mode", "always")
        cfg.set("assistant_harness_approval", "deny")
        cfg.set("assistant_harness_exec_tier", "read-only")
        cfg.set("chat_agent_write_trust_mode", "confirm")
        assert cfg.save() is True
        drawer.config = cfg
        emitted.clear()
        drawer.refresh()
        _settle()
        assert emitted == [], "refresh 读回不是一次写入"
        assert "执行引擎：内置" == drawer.fact_labels[0].text()
        assert "审批：一律拒绝" in drawer.fact_labels[1].text()
        assert drawer.fact_labels[1].isVisibleTo(drawer)
        assert not drawer.fact_labels[3].isVisibleTo(drawer)
        assert not drawer.extra_read_dirs.isVisibleTo(drawer)
        assert not drawer.rows["chat_agent_write_root"].isVisibleTo(drawer)
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer)

        # 再切回旧引擎：目录与重启提示的输入读回盘上那一份
        cfg = _config(base, engine="off", roots=long_root, write_root="D:/write-root")
        cfg.set("chat_agent_write_enabled", False)
        cfg.set("chat_agent_exec", False)
        cfg.set("chat_agent_exec_trust_mode", "always")
        cfg.set("assistant_harness_approval", "deny")
        cfg.set("assistant_harness_exec_tier", "read-only")
        cfg.set("chat_agent_write_trust_mode", "confirm")
        assert cfg.save() is True
        drawer.config = cfg
        drawer.refresh()
        _settle()
        assert "执行引擎：旧引擎" == drawer.fact_labels[0].text()
        assert not drawer.fact_labels[1].isVisibleTo(drawer)
        assert drawer.fact_labels[3].isVisibleTo(drawer)
        assert drawer.extra_read_dirs.isVisibleTo(drawer)
        assert drawer.rows["chat_agent_write_root"].text() == "D:/write-root"
        assert drawer.extra_read_dirs.roots() == [long_root]
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(drawer)

        # 页面级操作（开关来回、开合诊断组、刷新）不改写任何权限/授权键
        drawer.rows["chat_agent_tools"].click()
        drawer.rows["chat_agent_tools"].click()
        drawer.groups[2].set_detail_open(False)
        drawer.groups[2].set_detail_open(True)
        drawer.refresh()
        _settle()
        assert {key: drawer.config.get(key) for key in protected} == before
        assert _disk_values(base, protected) == before
        for key in REMOVED_CONTROLS:
            assert key not in drawer.rows
            assert drawer.findChild(QWidget, f"settingRow_{key}") is None
            assert drawer.findChild(QWidget, key) is None
        assert not [button for button in drawer.findChildren(QAbstractButton)
                    if button.objectName() in {
                        "assistantChatAgentWrite", "assistantChatAgentExec",
                        "assistantChatAgentExecTrust"}]
    finally:
        _close_drawer(drawer)


def test_engine_switch_reopen_keeps_migration_entry_available(tmp_path):
    from pet.assistant.panel import PAGE_MIGRATION, AssistantPanel
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_panel import _FakeService, _pump_deferred
    from pet.assistant.harness_config import HarnessConfigLink

    base = tmp_path / "migration"
    panel, pump = _panel(tmp_path, engine="pipe")
    try:
        drawer = panel.settings_drawer
        row = drawer.rows["assistant_migration_entry"]
        assert row.isVisibleTo(drawer)
        button = drawer.findChild(QAbstractButton, "assistantMigrationBtn")
        assert button is not None and button.isEnabled()
        button.click()
        _settle()
        assert panel.current_page() == PAGE_MIGRATION
        drawer.migration_requested.emit()
    finally:
        panel.close()
        panel.deleteLater()
        pump()

    # 用新 Config 重开面板，默认引擎选择仍按盘上那一份读回
    cfg = Config(base=base)
    cfg.set("assistant_harness_engine", "pipe")
    cfg.save()
    second = AssistantPanel(Config(base=base), service=_FakeService())
    second._config_link = lambda: HarnessConfigLink(lambda: FakeConnection())
    second.resize(940, 680)
    second.show()
    _settle()
    second.open_settings()
    _settle()
    second.settings_host.select("drawer")
    second.settings_drawer.groups[2].set_detail_open(True)
    _settle()
    try:
        assert second.settings_drawer.rows["assistant_migration_entry"].isVisibleTo(
            second.settings_drawer)
        assert "执行引擎：内置" == second.settings_drawer.fact_labels[0].text()
    finally:
        second.close()
        second.deleteLater()
        _pump_deferred()


# ================================================== 3. 依赖 / 重启 / 即时写入 / 失败回退
def test_write_root_restart_note_and_failure_rollback_still_work(tmp_path, monkeypatch):
    base = tmp_path / "cfg"
    cfg = _config(base, engine="off", write_root="D:/saved-root")
    drawer = _drawer(cfg)
    emitted: list = []
    drawer.settings_saved.connect(lambda: emitted.append(1))
    protected = (*REMOVED_CONTROLS, "chat_agent_write_trust_mode")
    before = {key: cfg.get(key) for key in protected}
    try:
        field = drawer.rows["chat_agent_write_root"]
        note = drawer.write_root_restart_note
        assert field.isVisibleTo(drawer)
        assert note.isHidden() is True

        field.setText("D:/next-root")
        _settle()
        assert note.isHidden() is False, "改动目录后要出现重启提示"
        assert "重启" in note.text()

        real_save = cfg.save
        monkeypatch.setattr(cfg, "save", lambda: False)
        drawer._save_write_root()
        _settle()
        assert emitted == [], "写失败不许发成功回执"
        assert cfg.get("chat_agent_write_root") == "D:/saved-root"
        assert _disk_values(base, ["chat_agent_write_root"]) == {
            "chat_agent_write_root": "D:/saved-root"}
        assert drawer.note.isHidden() is False and drawer.note.text()
        assert field.text() == "D:/saved-root", "控件要退回真实值"
        assert note.isHidden() is True, "退回已保存值后重启提示收回"

        monkeypatch.setattr(cfg, "save", real_save)
        field.setText("D:/next-root")
        _settle()
        assert note.isHidden() is False
        drawer._save_write_root()
        _settle()
        assert _disk_values(base, ["chat_agent_write_root"]) == {
            "chat_agent_write_root": "D:/next-root"}
        assert emitted == [1]
        assert note.isHidden() is True
        assert {key: cfg.get(key) for key in protected} == before
        assert _disk_values(base, protected) == before
    finally:
        _close_drawer(drawer)


def test_extra_read_dirs_write_failure_rolls_back_and_success_is_immediate(
        tmp_path, monkeypatch):
    base = tmp_path / "cfg"
    first = "D:/first-root"
    cfg = _config(base, engine="off", roots=first)
    drawer = _drawer(cfg)
    editor = drawer.extra_read_dirs
    changed: list = []
    editor.changed.connect(lambda: changed.append(1))
    protected = ("chat_agent_write_enabled", "chat_agent_exec",
                 "chat_agent_exec_trust_mode", "chat_agent_write_trust_mode")
    before = {key: cfg.get(key) for key in protected}
    try:
        real_save = cfg.save
        monkeypatch.setattr(cfg, "save", lambda: False)
        assert editor.add_root("D:/second-root") is False
        assert editor.roots() == [first], "失败后仍显示盘上原值"
        assert _disk_values(base, ["chat_agent_fs_roots"]) == {
            "chat_agent_fs_roots": first}
        assert changed == []
        assert editor.note.isHidden() is False and editor.note.text()
        assert editor.row_labels() == [first]
        assert drawer.note.isHidden() is True, "目录行自己的失败不写到页脚另一处"

        monkeypatch.setattr(cfg, "save", real_save)
        assert editor.add_root("D:/second-root") is True
        _settle()
        assert _disk_values(base, ["chat_agent_fs_roots"]) == {
            "chat_agent_fs_roots": f"{first};D:/second-root"}
        assert changed == [1]
        assert editor.row_labels() == [first, "D:/second-root"]
        assert editor.remove_root(first) is True
        _settle()
        assert _disk_values(base, ["chat_agent_fs_roots"]) == {
            "chat_agent_fs_roots": "D:/second-root"}
        assert changed == [1, 1]
        assert {key: cfg.get(key) for key in protected} == before
    finally:
        _close_drawer(drawer)


def test_write_trust_scope_copy_and_legacy_write_are_preserved(tmp_path, monkeypatch):
    drawer = _drawer(_config(tmp_path / "cfg", engine="off"))
    try:
        row = drawer.findChild(SettingsRow, "settingRow_chat_agent_write_trust_mode")
        desc = row.desc_label.text()
        assert "只对旧引擎生效" in desc and "不影响内置引擎" in desc
        assert settings_copy.ADVANCED_WRITE_TRUST_DESC in desc
        assert row.isVisibleTo(drawer)

        emitted: list = []
        drawer.settings_saved.connect(lambda: emitted.append(1))
        real_save = drawer.config.save
        monkeypatch.setattr(drawer.config, "save", lambda: False)
        drawer._write_trust.buttons()["confirm"].click()
        _settle()
        assert emitted == []
        assert drawer.config.get("chat_agent_write_trust_mode") == "always"
        assert drawer.note.isHidden() is False
        monkeypatch.setattr(drawer.config, "save", real_save)
        drawer._write_trust.buttons()["confirm"].click()
        _settle()
        assert emitted == [1]
        assert Config(base=tmp_path / "cfg").get("chat_agent_write_trust_mode") == "confirm"
    finally:
        _close_drawer(drawer)


# ================================================== 4. 长路径与窄窗几何
@pytest.mark.parametrize("width,height", SIZES)
def test_long_extra_read_dirs_wrap_without_horizontal_scroll(tmp_path, width, height):
    long_paths = [
        "C:/Users/me/Documents/Projects/very_long_directory_name_for_extra_read_"
        + "dirs_wrapping_test/" + "nested/" * 4 + "x" * 72,
        "D:/数据/科研实训/2026年冬季学期/非常长的目录名称用于验证折行与滚动条/"
        + "子目录/" + "y" * 56,
    ]
    panel, pump = _panel(tmp_path / f"{width}x{height}", engine="off",
                         roots=";".join(long_paths), size=(width, height))
    try:
        drawer = panel.settings_drawer
        scroll = panel.settings_page.findChild(QScrollArea, "ai-settings-page-drawer")
        assert scroll is not None
        assert scroll.horizontalScrollBar().maximum() == 0, (
            width, scroll.horizontalScrollBar().maximum())
        assert panel.settings_host._body.horizontalScrollBar().maximum() == 0

        editor = drawer.extra_read_dirs
        editor.ensurePolished()
        _settle()
        labels = editor.findChildren(QLabel, "assistantExtraReadDirsPath")
        assert [label.text() for label in labels] == long_paths
        assert editor.row_labels() == long_paths
        for label in labels:
            assert label.wordWrap() is True
            assert label.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Ignored
            assert label.toolTip() == label.text()
            assert bool(label.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse)
            assert label.width() > 0
            assert label.height() + 1 >= label.heightForWidth(label.width()), (
                label.text()[:20], label.height(), label.heightForWidth(label.width()))
            assert label.height() > label.fontMetrics().height() + 2, (
                "长路径没有折行", label.text()[:20], label.width(), label.height())
            box = label.rect().translated(label.mapTo(editor, label.rect().topLeft()))
            assert box.right() <= editor.width(), (width, label.text()[:20], box, editor.width())

        for button in editor.findChildren(QAbstractButton, "assistantExtraReadDirsRemove"):
            assert button.isVisibleTo(editor)
            box = button.rect().translated(button.mapTo(editor, button.rect().topLeft()))
            assert box.right() <= editor.width()
    finally:
        panel.close()
        panel.deleteLater()
        pump()
