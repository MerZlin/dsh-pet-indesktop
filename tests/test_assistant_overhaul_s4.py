"""工具管理同页导航、键盘闭环与 MCP 声明写入边界。"""

import json

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton, QScrollArea

from pet.assistant import mcp_settings as mcp
from tests import test_assistant_settings_simplified
from tests.test_assistant_settings_simplified import app

panel = test_assistant_settings_simplified.panel
Key = Qt.Key


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from pet.assistant import ai_settings_entry, fish_settings
    from pet.assistant.ai_settings_client import ProbeResult
    from pet.chat.models import SecretStore

    monkeypatch.setattr(ai_settings_entry, "connection_probe", lambda target: ProbeResult(False, "network_error", "离线"))
    monkeypatch.setattr(SecretStore, "get", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp, "default_probe", failed_probe)


def failed_probe(declaration):
    return {"servers": [{"serverId": item["serverId"], "status": "error", "reason": "HTTP 401"} for item in declaration["servers"]]}


def settle():
    for _ in range(5):
        app.processEvents()


def key(k):
    assert app.focusWidget()
    QTest.keyClick(app.focusWidget(), k)
    settle()


def focused(widget):
    assert widget.hasFocus(), (getattr(app.focusWidget(), "text", lambda: app.focusWidget())(), widget.accessibleName(), getattr(widget, "text", lambda: "")())
    parent = widget.parentWidget()
    while parent:
        if isinstance(parent, QScrollArea):
            viewport = parent.viewport()
            bounds = widget.rect().translated(widget.mapTo(viewport, QPoint()))
            assert viewport.rect().contains(bounds), (bounds, viewport.rect())
        parent = parent.parentWidget()


@pytest.fixture
def tools(panel):
    panel.resize(860, 580)
    panel.activateWindow()
    host = panel.settings_host
    host.select("drawer")
    panel.settings_drawer._manage_btn.setFocus()
    key(Key.Key_Space)
    assert host.subpage() == "skills"
    win = host.ai_window()
    return (host.findChild(QScrollArea, "ai-settings-page-capabilities"), win.skills_widget, win.mcp_widget)


def record(sid="docs"):
    return mcp.new_record(sid, "文档", {"kind": "http", "url": "https://example.invalid/mcp"})


def seed(widget, *records):
    path = widget.page.settings.store_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": mcp.STORE_VERSION, "servers": records}), encoding="utf8")
    widget.refresh()
    settle()
    return path


def test_same_page_shortcuts_and_tab_out_of_skills(tools):
    area, skills, widget = tools
    buttons = {b.text(): b for b in area.findChildren(QPushButton)}
    assert {"技能", "外部工具（MCP）"} <= buttons.keys()
    for name, target in [("外部工具（MCP）", widget.add_button), ("技能", skills.import_file_button)]:
        buttons[name].setFocus()
        key(Key.Key_Space)
        focused(target)
    skills.rescan_button.click()
    settle()
    for button in (skills.import_dir_button, skills.open_dir_button, skills.rescan_button, *(row["toggle"] for row in skills.row_actions), widget.add_button):
        key(Key.Key_Tab)
        focused(button)


def wheel(viewport, delta):
    point = viewport.rect().center()
    event = QWheelEvent(
        point,
        viewport.mapToGlobal(point),
        QPoint(),
        QPoint(0, delta),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    app.sendEvent(viewport, event)
    settle()


@pytest.mark.parametrize("servers", [False, True])
def test_list_wheel_hands_both_edges_to_page(tools, servers):
    area, skills, widget = tools
    if servers:
        seed(widget, *(record(str(i)) for i in range(18)))
    else:
        skills.list_rows.clear()
        for i in range(30):
            skills.list_rows.add_row(f"skill-{i}", "bundled · 测试", [])
        settle()
    scroll = (widget if servers else skills).list_rows.scroll
    inner, outer = scroll.verticalScrollBar(), area.verticalScrollBar()
    assert inner.maximum() > 0 and outer.maximum() > 0
    middle = outer.maximum() // 2
    outer.setValue(middle)
    inner.setValue(0)
    wheel(scroll.viewport(), -120)
    assert inner.value() > 0 and outer.value() == middle
    inner.setValue(inner.maximum())
    wheel(scroll.viewport(), -120)
    assert outer.value() > middle
    inner.setValue(0)
    wheel(scroll.viewport(), 120)
    assert outer.value() <= middle


@pytest.mark.parametrize("mode", ["json", "command", "url"])
def test_add_tab_order_and_cancel(tools, mode):
    _, _, widget = tools
    form = widget.add_form
    widget.add_button.setFocus()
    key(Key.Key_Space)
    focused(form.mode)
    form.set_mode(mode)
    fields = [form.json_text] if mode == "json" else [form.server_id_edit, form.label_edit, getattr(form, mode + "_edit")]
    for field in [*fields, form.save_button, form.cancel_button]:
        app.focusWidget().focusNextChild()
        settle()
        assert field.hasFocus(), f"Tab 焦点顺序错位：期望 {field}，实际 {app.focusWidget()}"
    key(Key.Key_Space)
    focused(widget.add_button)
    assert not widget.page.settings.store_path.exists()


def test_duplicate_import_cannot_replace_or_partly_write(tools):
    _, _, widget = tools
    path = seed(widget, record())
    before = path.read_bytes()
    widget.open_add_form()
    form = widget.add_form
    text = json.dumps([record("fresh"), record()])
    form.json_text.setPlainText(text)
    form.save_button.click()
    assert path.read_bytes() == before
    assert form.is_open() and "docs" in form.problem_label.text()
    assert form.json_text.toPlainText() == text
    form.json_text.setPlainText(json.dumps([record("fresh"), record(" fresh ")]))
    form.save_button.click()
    assert path.read_bytes() == before and form.is_open()


def test_add_save_and_edit_return_to_row_across_rebuild(tools):
    _, _, widget = tools
    items = [record(str(i)) for i in range(15)]
    seed(widget, *items)
    widget.open_add_form()
    form = widget.add_form
    original = dict(record(), limits={"maxTools": 2}, toolFilter={"allow": ["read"]})
    form.json_text.setPlainText(json.dumps(original))
    form.save_button.click()
    settle()
    row = widget.row_actions[-1]
    assert "edit" in row
    focused(row["edit"])
    key(Key.Key_Space)
    focused(form.label_edit)
    form.label_edit.setText("取消这次")
    widget.refresh()
    settle()
    key(Key.Key_Escape)
    focused(widget.row_actions[-1]["edit"])
    assert widget.page.settings.server("docs") == original
    key(Key.Key_Space)
    assert form.label_edit.text() == original["label"]
    form.label_edit.setText("资料")
    form.save_button.click()
    settle()
    focused(widget.row_actions[-1]["edit"])
    assert widget.page.settings.servers() == [*items, dict(original, label="资料")]


@pytest.mark.parametrize("bad", [123456789, None, 120000.0, "10", False])
def test_bad_timeout_is_literal_until_explicit_reset(tools, bad):
    _, _, widget = tools
    path = seed(widget, dict(record(), limits={"timeoutMs": bad, "maxTools": 3}))
    before = path.read_bytes()
    meta = widget.list_rows.rows[0].meta_label
    assert meta.isVisible() and json.dumps(bad) in meta.text() and mcp.timeout_range_text() in meta.text()
    row = widget.row_actions[0]
    row["edit"].click()
    settle()
    key(Key.Key_Escape)
    assert path.read_bytes() == before
    row["reset"].click()
    settle()
    assert widget.page.settings.server("docs")["limits"] == {"timeoutMs": mcp.DEFAULT_TIMEOUT_MS, "maxTools": 3}
    assert "reset" not in widget.row_actions[0]
    focused(widget.row_actions[0]["edit"])


def test_failure_and_disabled_state_readable_on_the_row(tools):
    _, _, widget = tools
    seed(widget, record())
    widget.row_actions[0]["toggle"].setFocus()
    key(Key.Key_Space)
    assert widget.wait_for_probe()
    settle()
    assert "鉴权失败" in widget.list_rows.rows[0].meta_label.text()
    focused(widget.row_actions[0]["toggle"])
    key(Key.Key_Space)
    assert "已关闭" in widget.list_rows.rows[0].meta_label.text()
    assert not widget.row_actions[0]["test"].isEnabled()


def test_keyboard_from_back_to_anchors_reveals_empty_message(tools):
    area, _, widget = tools
    key(Key.Key_Tab)
    assert app.focusWidget().text() == "技能"
    key(Key.Key_Tab)
    assert app.focusWidget().text() == "外部工具（MCP）"
    key(Key.Key_Tab)
    assert app.focusWidget().text() == "导入技能文件…"
    key(Key.Key_Backtab)
    assert app.focusWidget().text() == "外部工具（MCP）"
    key(Key.Key_Space)
    focused(widget.add_button)
    assert area.viewport().rect().contains(widget.summary.mapTo(area.viewport(), widget.summary.rect().bottomLeft()))


def test_edit_conflict_and_disk_failure_leave_input(tools):
    _, _, widget = tools
    path = seed(widget, record())
    widget.row_actions[0]["edit"].click()
    form = widget.add_form
    form.label_edit.setText("新名字")
    seed(widget, dict(record(), label="外部改动"))
    before = path.read_bytes()
    form.save_button.click()
    assert path.read_bytes() == before and form.is_open() and "变化" in form.problem_label.text()
    form.cancel_button.click()
    widget.row_actions[0]["edit"].click()
    form.label_edit.setText("重试")
    path.with_suffix(".json.tmp").mkdir()
    form.save_button.click()
    assert form.is_open() and form.problem_label.text() and form.label_edit.text() == "重试"
    assert path.read_bytes() == before


def test_change_address_keeps_headers_and_limits(tools):
    _, _, widget = tools
    item = dict(record(), limits={"maxTools": 3})
    item["transport"]["headers"] = [{"name": "Authorization", "credentialRef": "DOCS_ACCESS"}]
    seed(widget, item)
    widget.row_actions[0]["edit"].click()
    form = widget.add_form
    form.url_edit.setText("https://new.invalid/mcp")
    form.save_button.click()
    item["transport"]["url"] = "https://new.invalid/mcp"
    assert not form.is_open() and widget.page.settings.server("docs") == item
