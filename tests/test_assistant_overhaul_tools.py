# -*- coding: utf-8 -*-
"""UI 专项 K 批次：技能 / 外部工具（MCP）工具管理页。

覆盖：
1. 页首「技能」「外部工具（MCP）」锚点同级定位并把焦点送到目标，键盘可达。
2. 长列表滚轮到边界交给外页；短列表（内层不可滚）也直接交给外页。
3. 导入冲突、失败回执落在动作附近的可见区，焦点还给触发按钮；重复导入不覆盖原文件。
4. 添加 / 编辑取消回原触发点，失败保留输入与表单；只写 mcp.json，不动 Config。
5. 启停刷新后焦点留在重建后的同一行按钮；测试异常 / 超时显式落行、可重试、不卡在
   「正在测试…」；无效超时原样显示，只有显式「回到默认」才写盘。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, QPoint, Qt, Signal
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from pet.assistant import agent_pages, mcp_settings, skill_catalog
from pet.config import Config

app = QApplication.instance() or QApplication([])
Key = Qt.Key


def settle(rounds=6):
    for _ in range(rounds):
        app.processEvents()


def wait_for(widget, timeout_ms=5000):
    assert widget.wait_for_probe(timeout_ms), "探测没有在预算内落定"
    settle()


def write_skill(folder: Path, name: str, description: str = "一份技能"):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\nversion: 1.0\n---\n正文\n",
        encoding="utf-8")
    return path


def record(server_id="docs", label="文档", *, enabled=True, extra=None):
    item = mcp_settings.new_record(
        server_id, label, {"kind": "http", "url": f"https://example.invalid/{server_id}"})
    item["enabled"] = bool(enabled)
    if extra:
        item.update(extra)
    return item


def probe_with(status="ready", reason=""):
    def fake(declaration):
        if status == "raise":
            raise TimeoutError("timed out waiting for MCP handshake")
        return {"servers": [dict(serverId=item["serverId"], status=status,
                                 reason=reason, serverVersion="1.0", toolCount=2)
                            for item in declaration.get("servers") or []]}
    return fake


class _Picker(QObject):
    fileSelected = Signal(str)
    rejected = Signal()

    def __init__(self):
        super().__init__()
        self.opened = 0

    def open(self):
        self.opened += 1


def _server_records(count, *, enabled=True):
    return [record(f"srv-{i:02d}", f"服务 {i:02d}", enabled=enabled) for i in range(count)]


def _seed_mcp(path: Path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": mcp_settings.STORE_VERSION, "servers": list(records)}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")


@pytest.fixture
def tools(tmp_path):
    """一个最小工具管理页（真实 SkillCatalog / McpSettings + 假探针），挂在可滚动窗口里。"""
    root = tmp_path / "user-skills"
    root.mkdir(parents=True, exist_ok=True)
    skills_path = tmp_path / "skills.json"
    catalog = skill_catalog.SkillCatalog(skills_path, [("user", root)])
    skills = agent_pages.SkillsWidget(
        skill_catalog.SkillsPage(catalog), user_root=root, compact=True)
    mcp_path = tmp_path / "mcp.json"
    settings = mcp_settings.McpSettings(mcp_path)
    widget = agent_pages.McpWidget(
        mcp_settings.McpPage(settings, probe=probe_with()), compact=True)
    caps = agent_pages.CapabilitiesWidget(None, [
        (agent_pages.SKILLS_TAB_TITLE, skills),
        (agent_pages.MCP_TAB_TITLE, widget),
    ])
    caps.widget.resize(720, 420)
    caps.widget.show()
    caps.widget.activateWindow()
    settle()
    yield {
        "caps": caps, "skills": skills, "mcp": widget,
        "catalog": catalog, "settings": settings,
        "root": root, "skills_path": skills_path, "mcp_path": mcp_path,
    }
    caps.widget.close()
    caps.widget.deleteLater()
    settle()


def anchors(caps):
    page = caps.page_view
    return [b for b in page.findChildren(QPushButton)
            if b.property("capabilityAnchor")]


def wheel(viewport, delta):
    point = viewport.rect().center()
    event = QWheelEvent(
        point, viewport.mapToGlobal(point), QPoint(), QPoint(0, delta),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False)
    app.sendEvent(viewport, event)
    settle()


# --------------------------------------------------------------- 锚点与滚轮
def test_anchors_jump_to_sections_and_focus_keyboard_targets(tools):
    skills, widget = tools["skills"], tools["mcp"]
    for i in range(24):
        write_skill(tools["root"] / f"skill-{i:02d}", f"skill-{i:02d}")
    skills.refresh()
    _seed_mcp(tools["mcp_path"], _server_records(16))
    widget.refresh()
    settle()
    caps = tools["caps"]
    area = caps.widget
    assert area.verticalScrollBar().maximum() > 0

    buttons = anchors(caps)
    assert [b.text() for b in buttons] == ["技能", "外部工具（MCP）"]
    assert all(b.property("capabilityAnchor") for b in buttons)
    assert all(b.accessibleDescription() for b in buttons)

    buttons[1].setFocus(Qt.FocusReason.TabFocusReason)
    QTest.keyClick(buttons[1], Key.Key_Space)
    settle()
    assert app.focusWidget() is widget.add_button
    assert area.viewport().rect().contains(
        widget.add_button.mapTo(area.viewport(), QPoint(0, 0)))

    QTest.keyClick(widget.add_button, Key.Key_Space)
    settle()
    assert widget.add_form.is_open() and app.focusWidget() is widget.add_form.mode
    QTest.keyClick(app.focusWidget(), Key.Key_Escape)
    settle()
    assert not widget.add_form.is_open() and app.focusWidget() is widget.add_button

    buttons[0].setFocus(Qt.FocusReason.TabFocusReason)
    QTest.keyClick(buttons[0], Key.Key_Space)
    settle()
    assert app.focusWidget() is skills.import_file_button
    assert area.viewport().rect().contains(
        skills.import_file_button.mapTo(area.viewport(), QPoint(0, 0)))


def test_skill_actions_are_grouped_import_open_rescan(tools):
    skills = tools["skills"]
    # 导入两枚是标准按钮；打开目录 / 重扫是紧凑文字动作，中间用可换行的空隙分组。
    assert skills.open_dir_button.property("capabilityAction") is True
    assert skills.rescan_button.property("capabilityAction") is True
    assert skills.import_file_button.property("capabilityAction") in (None, False)
    assert skills.import_dir_button.property("capabilityAction") in (None, False)
    actions = skills.widget.layout().itemAt(0).layout()
    texts = []
    for i in range(actions.count()):
        item = actions.itemAt(i)
        widget = item.widget() if item is not None else None
        if widget is not None:
            texts.append(widget.text() if hasattr(widget, "text") else "")
    assert texts == ["导入技能文件…", "导入技能目录…", "", "打开技能目录", "", "重新扫描"]


@pytest.mark.parametrize("which", ["skills", "mcp"])
def test_wheel_hands_off_at_inner_boundary_in_both_directions(tools, which):
    skills, widget = tools["skills"], tools["mcp"]
    for i in range(24):
        write_skill(tools["root"] / f"skill-{i:02d}", f"skill-{i:02d}")
    skills.refresh()
    _seed_mcp(tools["mcp_path"], _server_records(16))
    widget.refresh()
    settle()
    caps = tools["caps"]
    area = caps.widget
    page = tools[which]
    scroll = page.list_rows.scroll
    inner, outer = scroll.verticalScrollBar(), area.verticalScrollBar()
    assert inner.maximum() > 0 and outer.maximum() > 0
    middle = outer.maximum() // 2
    outer.setValue(middle)
    inner.setValue(0)
    outer_before = outer.value()
    wheel(scroll.viewport(), -120)
    assert inner.value() > 0
    assert outer.value() == outer_before
    inner.setValue(inner.maximum())
    wheel(scroll.viewport(), -120)
    assert outer.value() > outer_before
    after_down = outer.value()
    inner.setValue(0)
    wheel(scroll.viewport(), 120)
    assert outer.value() < after_down


def test_short_inner_list_hands_wheel_directly_to_outer_page(tools):
    skills, widget = tools["skills"], tools["mcp"]
    write_skill(tools["root"] / "only-one", "only-one")
    skills.refresh()
    _seed_mcp(tools["mcp_path"], _server_records(16))
    widget.refresh()
    settle()
    caps = tools["caps"]
    area = caps.widget
    outer = area.verticalScrollBar()
    inner = skills.list_rows.scroll.verticalScrollBar()
    assert inner.maximum() == 0
    middle = outer.maximum() // 2
    outer.setValue(middle)
    wheel(skills.list_rows.scroll.viewport(), -120)
    assert outer.value() > middle


# --------------------------------------------------------------- 技能焦点与冲突
def test_skill_toggle_refresh_keeps_focus_on_the_rebuilt_row_button(tools):
    skills = tools["skills"]
    write_skill(tools["root"] / "alpha", "alpha")
    write_skill(tools["root"] / "beta", "beta")
    skills.refresh()
    settle()
    button = skills.row_actions[0]["toggle"]
    button.setFocus(Qt.FocusReason.TabFocusReason)
    settle()
    QTest.keyClick(button, Key.Key_Space)
    settle()
    assert app.focusWidget() is skills.row_actions[0]["toggle"]
    assert skills.row_actions[0]["toggle"].text() == "启用"
    assert tools["skills_path"].is_file()
    assert '"alpha"' in tools["skills_path"].read_text(encoding="utf8")


def test_skill_import_conflict_is_visible_and_focus_returns_to_trigger(
        tools, monkeypatch):
    skills = tools["skills"]
    existing = write_skill(tools["root"] / "alpha", "alpha", "已经改过的那一份")
    before = existing.read_bytes()
    incoming = tools["root"].parent / "incoming" / "SKILL.md"
    incoming.parent.mkdir(parents=True, exist_ok=True)
    incoming.write_text(
        "---\nname: alpha\ndescription: 同名冲突\n---\n新正文\n", encoding="utf8")
    picker = _Picker()
    monkeypatch.setattr(agent_pages.SkillsWidget, "picker_for",
                        lambda self, *, pick_directory: picker, raising=False)
    button = skills.import_file_button
    button.setFocus(Qt.FocusReason.TabFocusReason)
    settle()
    button.click()
    assert picker.opened == 1
    picker.fileSelected.emit(str(incoming))
    for _ in range(4):
        settle(1)
    assert existing.read_bytes() == before, "冲突导入不许覆盖已有技能"
    assert "没导入" in skills.status_label.text()
    assert "已经有一个叫" in skills.status_label.text()
    assert skills.status_label.property("tone") == "fail"
    assert skills.status_label.isVisible()
    area = tools["caps"].widget
    rect = skills.status_label.rect().translated(
        skills.status_label.mapTo(area.viewport(), QPoint()))
    assert area.viewport().rect().intersects(rect), "冲突回执必须落在可见区"
    assert app.focusWidget() is button
    # 取消系统选择器也把焦点还给触发按钮。
    button.click()
    picker.rejected.emit()
    for _ in range(4):
        settle(1)
    assert app.focusWidget() is button


# --------------------------------------------------------------- MCP 表单与恢复
def test_add_edit_cancel_returns_focus_and_leaves_disk_untouched(tools):
    widget = tools["mcp"]
    mcp_path = tools["mcp_path"]
    widget.add_button.setFocus(Qt.FocusReason.TabFocusReason)
    settle()
    QTest.keyClick(widget.add_button, Key.Key_Space)
    settle()
    form = widget.add_form
    assert form.is_open() and app.focusWidget() is form.mode
    QTest.keyClick(app.focusWidget(), Key.Key_Escape)
    settle()
    assert not form.is_open() and app.focusWidget() is widget.add_button
    assert not mcp_path.exists()

    _seed_mcp(mcp_path, [record()])
    widget.refresh()
    settle()
    before = mcp_path.read_bytes()
    edit = widget.row_actions[0]["edit"]
    edit.setFocus(Qt.FocusReason.TabFocusReason)
    settle()
    QTest.keyClick(edit, Key.Key_Space)
    settle()
    assert form.is_open() and app.focusWidget() is form.label_edit
    form.label_edit.setText("改了但不保存")
    QTest.keyClick(app.focusWidget(), Key.Key_Escape)
    settle()
    assert not form.is_open()
    assert app.focusWidget() is widget.row_actions[0]["edit"]
    assert mcp_path.read_bytes() == before


def test_add_conflict_keeps_form_and_input_then_cancel_restores_focus(tools):
    widget = tools["mcp"]
    mcp_path = tools["mcp_path"]
    _seed_mcp(mcp_path, [record()])
    widget.refresh()
    before = mcp_path.read_bytes()
    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_JSON)
    text = json.dumps(record())
    form.json_text.setPlainText(text)
    form.save_button.click()
    settle()
    assert mcp_path.read_bytes() == before
    assert form.is_open() and "docs" in form.problem_label.text()
    assert form.json_text.toPlainText() == text
    QTest.keyClick(form.json_text, Key.Key_Escape)
    settle()
    assert not form.is_open()
    assert app.focusWidget() is widget.add_button


def test_probe_exception_timeout_lands_on_row_and_retry_recovers_focus(tools):
    widget = tools["mcp"]
    mcp_path = tools["mcp_path"]
    _seed_mcp(mcp_path, [record(), record("search", "搜索")])
    from pet.assistant.mcp_settings import McpPage
    page = McpPage(tools["settings"])
    state = {"mode": "raise"}

    def probe(declaration):
        if state["mode"] == "raise":
            raise TimeoutError("timed out waiting for MCP handshake")
        return probe_with()(declaration)

    page.probe = probe
    widget.page = page
    widget.refresh()
    widget.start_probe()
    wait_for(widget)
    meta = widget.list_rows.rows[0].meta_label.text()
    assert "超时" in meta and "timed out" in meta, meta
    assert "正在测试" not in widget.status_label.text()
    assert widget.status_label.property("tone") == "fail"

    test_button = widget.row_actions[0]["test"]
    test_button.setFocus(Qt.FocusReason.TabFocusReason)
    settle()
    QTest.keyClick(test_button, Key.Key_Space)
    wait_for(widget)
    assert "正在测试" not in widget.status_label.text()
    assert app.focusWidget() is widget.row_actions[0]["test"]
    for drawn in widget.list_rows.rows:
        meta = drawn.meta_label.text()
        assert "超时" in meta, meta
        assert "连不上本机执行引擎" not in meta, meta

    state["mode"] = "ready"
    QTest.keyClick(app.focusWidget(), Key.Key_Space)
    settle()
    wait_for(widget)
    assert "通了" in widget.list_rows.rows[0].meta_label.text()
    assert "通了" in widget.list_rows.rows[1].meta_label.text()
    assert widget.status_label.text().startswith("docs：通了")
    assert app.focusWidget() is widget.row_actions[0]["test"]


def test_cancel_probe_clears_probing_state_and_late_result_is_ignored(tools):
    widget = tools["mcp"]
    mcp_path = tools["mcp_path"]
    _seed_mcp(mcp_path, [record()])
    release = threading.Event()

    def slow(declaration):
        assert release.wait(10), "夹具：探针没有被放行"
        return probe_with()(declaration)

    from pet.assistant.mcp_settings import McpPage
    page = McpPage(tools["settings"], probe=slow)
    widget.page = page
    widget.refresh()
    widget.start_probe()
    assert "正在测试" in widget.status_label.text()
    widget.cancel_probe()
    assert "正在测试" not in widget.status_label.text()
    assert "已取消测试" in widget.status_label.text()
    assert widget.row_actions[0]["test"].text() == "测试连接"
    release.set()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert "未连过" in widget.list_rows.rows[0].meta_label.text()


def test_invalid_timeout_is_literal_until_explicit_reset(tools):
    widget = tools["mcp"]
    mcp_path = tools["mcp_path"]
    _seed_mcp(mcp_path, [record(extra={"limits": {"timeoutMs": 120000.0,
                                                 "maxTools": 3}})])
    widget.refresh()
    maybe = mcp_settings.timeout_notice(widget.page.settings.server("docs"),
                                        reset_only=True)
    widget.test_texts["docs"] = "上次测试：通了"
    widget.refresh()
    settle()
    before = mcp_path.read_bytes()
    meta = widget.list_rows.rows[0].meta_label.text()
    assert maybe in meta
    assert "120000.0" in meta
    assert mcp_settings.timeout_range_text() in meta
    row = widget.row_actions[0]
    assert "reset" in row
    edit = row["edit"]
    edit.setFocus(Qt.FocusReason.TabFocusReason)
    settle()
    QTest.keyClick(edit, Key.Key_Space)
    settle()
    QTest.keyClick(app.focusWidget(), Key.Key_Escape)
    settle()
    assert mcp_path.read_bytes() == before, "仅打开/取消编辑不许改坏超时"
    assert app.focusWidget() is widget.row_actions[0]["edit"]
    widget.row_actions[0]["reset"].click()
    settle()
    record_after = widget.page.settings.server("docs")
    assert record_after["limits"]["timeoutMs"] == mcp_settings.DEFAULT_TIMEOUT_MS
    assert record_after["limits"]["maxTools"] == 3
    assert "reset" not in widget.row_actions[0]
    assert app.focusWidget() is widget.row_actions[0]["edit"]


# --------------------------------------------------------------- 键盘链与单写者
def test_tab_chain_from_anchors_to_add_form(tools):
    write_skill(tools["root"] / "alpha", "alpha")
    tools["skills"].refresh()
    settle()
    buttons = anchors(tools["caps"])
    buttons[0].setFocus(Qt.FocusReason.TabFocusReason)
    settle()
    seen = [app.focusWidget()]
    for _ in range(5):
        QTest.keyClick(app.focusWidget(), Key.Key_Tab)
        settle()
        seen.append(app.focusWidget())
    assert seen[1] is buttons[1]
    assert seen[2] is tools["skills"].import_file_button
    assert seen[3] is tools["skills"].import_dir_button
    assert seen[4] is tools["skills"].open_dir_button
    assert seen[5] is tools["skills"].rescan_button
    QTest.keyClick(app.focusWidget(), Key.Key_Tab)
    settle()
    assert app.focusWidget() is tools["skills"].row_actions[0]["toggle"]
    QTest.keyClick(app.focusWidget(), Key.Key_Tab)
    settle()
    assert app.focusWidget() is tools["skills"].row_actions[0]["delete"]
    QTest.keyClick(app.focusWidget(), Key.Key_Tab)
    settle()
    assert app.focusWidget() is tools["mcp"].add_button
    QTest.keyClick(app.focusWidget(), Key.Key_Space)
    settle()
    assert app.focusWidget() is tools["mcp"].add_form.mode
    QTest.keyClick(app.focusWidget(), Key.Key_Tab)
    settle()
    assert app.focusWidget() is tools["mcp"].add_form.json_text


def test_real_backend_writes_only_mcp_json_and_skills_file(tmp_path):
    config = Config(base=tmp_path)
    config.set("assistant_harness_engine", "off")
    assert config.save() is True
    config_path = Path(config.dir) / "config.json"
    config_before = config_path.read_bytes()

    settings = agent_pages.settings_for(config)
    widget = agent_pages.McpWidget(
        agent_pages.page_for_mcp(config, probe=probe_with()), compact=True)
    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_URL)
    form.server_id_edit.setText("docs")
    form.url_edit.setText("https://example.invalid/mcp")
    form.save_button.click()
    settle()
    assert config_path.read_bytes() == config_before, "MCP 记录不许混进 Config"
    assert settings.store_path.is_file()
    assert settings.server("docs")["transport"]["url"] == "https://example.invalid/mcp"

    root = agent_pages.user_skills_dir(config)
    skills = agent_pages.SkillsWidget(
        agent_pages.page_for_skills(config), user_root=root, compact=True)
    source = tmp_path / "outside" / "SKILL.md"
    source.parent.mkdir()
    source.write_text(
        "---\nname: imported\ndescription: 从外面导入\n---\n正文\n", encoding="utf8")
    assert skills.import_skill(source) is None
    assert (root / "imported" / "SKILL.md").is_file()
    assert config_path.read_bytes() == config_before, "技能导入不许写 Config"
