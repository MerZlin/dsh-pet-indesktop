# -*- coding: utf-8 -*-
"""P0（2026-11-17）· 技能页与 MCP 页：除了**能看**，还要**能用**。

走查实测（当天）：两页都只有一张表。底层能力全在——`skill_catalog.set_enabled`、
`mcp_settings.upsert` / `remove` / `set_enabled` / `test_connection`——但用户摸不到，
"能力不缺、入口缺失"。这一层补的就是控件与接线；判据仍然留在两个纯逻辑模块里，
本文件不重复它们的真值表。

四条守卫：

1. **技能页有四个按钮、每行有启停。** 点启停必须真的调到 `skill_catalog` 的接口
   （这里用替身记下入参），导入失败必须在页面上看得见。
2. **MCP 页两条路都能加一台服务器**（粘贴 JSON / 填命令行或网址），保存后这一页的
   行列表里出现（B6 起两页都是「一行一个 widget」的 `_RowList`，没有表格行号了）。
3. **「测试连接」四种结果分开说**：通了 / 鉴权失败 / 地址不通 / 超时——四句人话互不相同，
   每句都写在这一行上，不是"失败"两个字。
4. **删除要二次确认，默认是「否」**：取消时一个字节都不动（默认方向即取消）。
5. **加服务器与删服务器都在页内完成**（2026-11-18 起）：表单在同一页里展开、确认条在同一页
   里收起，`Esc` 只取消这一次页内输入。原来那几张 `QDialog` / `QMessageBox` 已经删掉，所以
   这里的用例驱动的是页面上的控件，而不是一个模态框。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from PySide6.QtCore import QObject, Signal

from pet.assistant import agent_pages, mcp_settings, skill_catalog


def drawn_names(widget):
    """这一页上**画出来的行名**（顺序 = 用户看到的顺序）。

    B6 把技能页与 MCP 页从 `QTableWidget` 换成 `_RowList`（一行一个 widget，没有表头、
    没有单元格），所以"第 0 行第 4 格"这种定位不再存在。判据从"表格里那一格写了什么"
    换成"列表里画出来的那一行写了什么"——比 `rowCount()` 更硬：它证明行真的进了列表，
    而不只是某个计数器变了。
    """
    return widget.list_rows.texts()


# --------------------------------------------------------------- 替身与夹具
class _FakeCatalog:
    def __init__(self, roots, problems=()):
        self._roots = list(roots)
        self._problems = list(problems)

    def problems(self):
        return list(self._problems)

    def roots(self):
        return list(self._roots)


class _FakeSkillsPage:
    """技能页的替身：只记下"被点的那一次启停"，证明按钮接在目录的接口上。"""

    def __init__(self, rows, roots=(), problems=()):
        self._rows = list(rows)
        self.calls = []
        self.reads = 0
        self.catalog = _FakeCatalog(roots, problems)

    def visible_rows(self):
        self.reads += 1
        return list(self._rows)

    def describe(self, row):
        return f"{row.name} 的说明"

    def set_enabled(self, name, enabled):
        self.calls.append((name, enabled))
        return None


def _row(name="alpha", *, enabled=True, status="ready", kind="user"):
    return skill_catalog.SkillRow(
        id=f"{kind}:skills/{name}/SKILL.md",
        name=name,
        description=f"{name} 的描述",
        source_kind=kind,
        source=f"skills/{name}/SKILL.md",
        digest="sha256:0",
        version="1.0",
        status=status if enabled else "disabled",
        enabled=enabled,
    )


def _skill_file(folder: Path, name: str, description: str = "一份技能") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n正文\n", encoding="utf-8"
    )
    return path


def _mcp_settings(tmp_path: Path) -> mcp_settings.McpSettings:
    return mcp_settings.McpSettings(tmp_path / "mcp.json")


def _probe_kind(kind: str):
    """四种回答的探针：只有拿到这一台 server 的请求才回答，别的一律空表。"""

    def probe(declaration):
        states = {
            "ready": {"status": "ready", "toolCount": 2, "serverInfo": {"name": "x"}},
            "auth": {"status": "error", "reason": "HTTP 401 Unauthorized"},
            "refused": {"status": "error", "reason": "Connection refused"},
            "slow": {"status": "error", "reason": "handshake timed out after 10s"},
        }[kind]
        return {
            "servers": [dict(states, serverId=item["serverId"])
                        for item in declaration["servers"]]
        }

    return probe


class _FakePicker(QObject):
    """系统选择器的替身：`open()` 之后**立刻返回**，选完由信号把人叫回来。

    这正是产品那条异步口径的形状（`QFileDialog` 实例 + `open()`）：调用点不许在一次点击里
    等用户选完，所以这里也不需要任何事件循环就能证明"选之前什么都没发生"。
    """

    fileSelected = Signal(str)
    rejected = Signal()

    def __init__(self):
        super().__init__()
        self.opened = 0
        self.raised = 0

    def open(self) -> None:
        self.opened += 1

    def raise_(self) -> None:  # noqa: A003 - 与 QWidget 同名，替身只需要这两个动作
        self.raised += 1

    def activateWindow(self) -> None:  # noqa: N802 - 同上
        return None


def _fake_picker(monkeypatch) -> _FakePicker:
    """把「建一个系统选择器」这一处换掉（产品代码仍然只认 `QFileDialog`）。"""
    picker = _FakePicker()
    monkeypatch.setattr(
        agent_pages.SkillsWidget, "picker_for",
        lambda self, *, pick_directory: picker, raising=False)
    return picker


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


# --------------------------------------------------------------- ① 技能页
def test_the_skills_page_has_import_open_rescan_and_per_row_toggle(tmp_path, qapp):
    page = _FakeSkillsPage([_row("alpha"), _row("beta", enabled=False)])
    widget = agent_pages.SkillsWidget(page, user_root=tmp_path / "skills")

    for button in (
        widget.import_file_button,
        widget.import_dir_button,
        widget.open_dir_button,
        widget.rescan_button,
    ):
        assert button.isEnabled(), f"{button.text()} 必须是可点的"
    assert "导入" in widget.import_file_button.text()
    assert "目录" in widget.import_dir_button.text()
    assert "打开" in widget.open_dir_button.text()
    assert "重" in widget.rescan_button.text()

    # 每行一枚启停开关，文字跟着当前状态走。
    toggles = [row["toggle"] for row in widget.row_actions]
    assert len(toggles) == 2
    assert toggles[0].text() == "停用", "开着的技能，按钮该是停用"
    assert toggles[1].text() == "启用", "关着的技能，按钮该是启用"


def test_clicking_a_toggle_calls_the_catalog_with_the_next_state(tmp_path, qapp):
    page = _FakeSkillsPage([_row("alpha"), _row("beta", enabled=False)])
    widget = agent_pages.SkillsWidget(page, user_root=tmp_path / "skills")

    widget.row_actions[0]["toggle"].click()
    widget.row_actions[1]["toggle"].click()
    assert page.calls == [("alpha", False), ("beta", True)], page.calls


def test_a_failed_toggle_is_visible_on_the_page(tmp_path, qapp):
    class _Refusing(_FakeSkillsPage):
        def set_enabled(self, name, enabled):
            self.calls.append((name, enabled))
            return "启停记录写不进去（磁盘满了）"

    page = _Refusing([_row("alpha")])
    widget = agent_pages.SkillsWidget(page, user_root=tmp_path / "skills")
    widget.row_actions[0]["toggle"].click()
    assert page.calls == [("alpha", False)]
    assert "磁盘满了" in widget.status_label.text(), "失败必须写在页面上"


def test_open_directory_goes_through_the_opener_with_the_skills_root(tmp_path, qapp):
    page = _FakeSkillsPage([_row("alpha")])
    opened = []
    widget = agent_pages.SkillsWidget(
        page, user_root=tmp_path / "skills", opener=opened.append
    )
    widget.open_dir_button.click()
    assert opened == [tmp_path / "skills"], opened


def test_rescan_reads_the_catalog_again(tmp_path, qapp):
    page = _FakeSkillsPage([_row("alpha")])
    widget = agent_pages.SkillsWidget(page, user_root=tmp_path / "skills")
    before = page.reads
    widget.rescan_button.click()
    assert page.reads > before, "重新扫描必须真的再读一遍目录"


def test_importing_a_file_copies_it_into_the_user_root(tmp_path, qapp, monkeypatch):
    picked = _skill_file(tmp_path / "outside", "picked", "从外面导入的")
    picker = _fake_picker(monkeypatch)
    user_root = tmp_path / "state" / "skills"
    page = _FakeSkillsPage([_row("alpha")])
    widget = agent_pages.SkillsWidget(page, user_root=user_root)

    widget.import_file_button.click()
    assert picker.opened == 1, "点一下要真的把系统选择器打开"
    assert not (user_root / "picked").exists(), (
        "选之前什么都不许发生：调用点必须立刻返回，不许在点击里等用户")

    picker.fileSelected.emit(str(picked))
    copied = user_root / "picked" / "SKILL.md"
    assert copied.is_file(), "导入要真的把文件复制到「你自己装的」目录"
    assert copied.read_bytes() == picked.read_bytes()
    assert "picked" in widget.status_label.text()


def test_importing_a_directory_copies_its_skill_file(tmp_path, qapp, monkeypatch):
    folder = tmp_path / "outside" / "packed"
    _skill_file(folder, "packed", "一个目录形态的技能")
    picker = _fake_picker(monkeypatch)
    user_root = tmp_path / "state" / "skills"
    widget = agent_pages.SkillsWidget(
        _FakeSkillsPage([_row("alpha")]), user_root=user_root
    )
    widget.import_dir_button.click()
    assert picker.opened == 1
    picker.fileSelected.emit(str(folder))
    assert (user_root / "packed" / "SKILL.md").is_file()


def test_a_broken_import_is_reported_not_silent(tmp_path, qapp, monkeypatch):
    broken = tmp_path / "outside" / "broken.md"
    broken.parent.mkdir(parents=True)
    broken.write_text("没有 front matter\n", encoding="utf-8")
    picker = _fake_picker(monkeypatch)
    user_root = tmp_path / "state" / "skills"
    widget = agent_pages.SkillsWidget(
        _FakeSkillsPage([_row("alpha")]), user_root=user_root
    )
    widget.import_file_button.click()
    picker.fileSelected.emit(str(broken))
    assert "front matter" in widget.status_label.text()
    assert not user_root.exists() or not any(user_root.iterdir())


# --------------------------------------------------------------- ② MCP 加服务器
def test_a_server_can_be_added_by_pasting_its_json(tmp_path, qapp):
    settings = _mcp_settings(tmp_path)
    page = mcp_settings.McpPage(settings, probe=_probe_kind("ready"))
    widget = agent_pages.McpWidget(page)

    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_JSON)
    form.json_text.setPlainText(json.dumps({
        "mcpServers": {
            "filesystem": {"command": "npx", "args": ["-y", "@mcp/server-fs"]}
        }
    }))
    form.save_button.click()

    assert not form.is_open(), form.problem_label.text()
    assert form.problem_label.text() == "", form.problem_label.text()
    names = drawn_names(widget)
    assert len(names) == 1 and "filesystem" in names[0], names
    # 新契约：这一行的三枚动作挂**在这一行**上（原来是表格里的单元格控件）。
    row = widget.list_rows.rows[0]
    assert widget.row_actions[0]["test"] in row.buttons, row.buttons
    stored = settings.servers()
    assert len(stored) == 1
    assert stored[0]["transport"]["command"] == ["npx", "-y", "@mcp/server-fs"]
    assert stored[0]["enabled"] is False, "新加的一台默认关着，用户自己打开它"


def test_a_server_can_be_added_by_filling_a_command_line(tmp_path, qapp):
    settings = _mcp_settings(tmp_path)
    page = mcp_settings.McpPage(settings, probe=_probe_kind("ready"))
    widget = agent_pages.McpWidget(page)

    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_COMMAND)
    form.server_id_edit.setText("fix")
    form.label_edit.setText("修东西那台")
    form.command_edit.setText("python -m some_server --flag 1")
    form.save_button.click()

    assert not form.is_open(), form.problem_label.text()
    names = drawn_names(widget)
    assert len(names) == 1 and "fix" in names[0], names
    assert settings.servers()[0]["transport"]["command"] == [
        "python", "-m", "some_server", "--flag", "1"
    ]


def test_a_server_can_be_added_by_filling_a_url(tmp_path, qapp):
    settings = _mcp_settings(tmp_path)
    page = mcp_settings.McpPage(settings, probe=_probe_kind("ready"))
    widget = agent_pages.McpWidget(page)

    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_URL)
    form.server_id_edit.setText("web")
    form.url_edit.setText("https://example.test/mcp")
    form.save_button.click()

    assert not form.is_open(), form.problem_label.text()
    names = drawn_names(widget)
    assert len(names) == 1 and "web" in names[0], names
    assert settings.servers()[0]["transport"] == {
        "kind": "http", "url": "https://example.test/mcp"
    }


def test_a_quoted_path_with_spaces_survives_a_command_line(tmp_path, qapp):
    """一行命令里带空格的路径：引号内不切分，引号本身不进 argv（两个平台同一份结果）。"""
    tokens = mcp_settings.command_tokens(
        '"C:\\Program Files\\node\\node.exe" server.js --flag "a b"'
    )
    assert tokens == [
        "C:\\Program Files\\node\\node.exe", "server.js", "--flag", "a b"
    ], tokens


def test_importing_the_same_skill_twice_does_not_overwrite_the_first_one(
    tmp_path, qapp, monkeypatch
):
    user_root = tmp_path / "state" / "skills"
    already = _skill_file(user_root / "picked", "picked", "我已经改过的那一份")
    incoming = _skill_file(tmp_path / "outside", "picked", "外面那一份")
    picker = _fake_picker(monkeypatch)
    widget = agent_pages.SkillsWidget(
        _FakeSkillsPage([_row("alpha")]), user_root=user_root
    )
    widget.import_file_button.click()
    picker.fileSelected.emit(str(incoming))
    assert already.read_text(encoding="utf-8").find("我已经改过的那一份") != -1
    assert "已经有一个叫" in widget.status_label.text()


def test_a_bad_paste_keeps_the_form_open_with_a_reason(tmp_path, qapp):
    """粘错东西：面**不收起**，原因写在页面上（静默收起等于把失败藏了）。"""
    widget = agent_pages.McpWidget(mcp_settings.McpPage(_mcp_settings(tmp_path)))
    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_JSON)
    form.json_text.setPlainText("{ 这不是 JSON")
    form.save_button.click()

    assert form.is_open(), "粘错了就该停在这一页里，不许静默收起"
    assert "JSON" in form.problem_label.text(), form.problem_label.text()


# --------------------------------------------------------------- ③ 测试连接四态
def test_test_connection_tells_four_results_apart(tmp_path, qapp):
    cases = {
        "ready": ("connected", "通了"),
        "auth": ("auth_failed", "鉴权失败"),
        "refused": ("unreachable", "地址不通"),
        "slow": ("timeout", "超时"),
    }
    texts = []
    for kind, (expected_code, expected_word) in cases.items():
        settings = _mcp_settings(tmp_path / kind)
        settings.upsert(mcp_settings.new_record(
            "srv", "Srv", {"kind": "stdio", "command": ["python"]}
        ))
        page = mcp_settings.McpPage(settings, probe=_probe_kind(kind))
        result = page.test_connection("srv")
        assert result["verdict"] == expected_code, (kind, result)
        assert expected_word in result["text"], (kind, result["text"])
        texts.append(result["text"])
    assert len(set(texts)) == 4, "四种结果不许共用一句话"


def test_the_row_shows_the_test_result_after_the_button_is_pressed(tmp_path, qapp):
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    widget = agent_pages.McpWidget(
        mcp_settings.McpPage(settings, probe=_probe_kind("auth"))
    )
    widget.row_actions[0]["test"].click()
    assert len(drawn_names(widget)) == 1, drawn_names(widget)
    # 结果落在这一行的**次行**上（`_ListRow.meta_label`），并带「测试：」这个键——
    # 原来是第 4 格的那段说明文字，B6 把它并进了同一行的次行。
    meta = widget.list_rows.rows[0].meta_label.text()
    assert "测试：" in meta, meta
    assert "鉴权失败" in meta, meta
    assert "鉴权失败" in widget.status_label.text()


def test_a_server_is_switched_on_from_its_row(tmp_path, qapp):
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    widget = agent_pages.McpWidget(
        mcp_settings.McpPage(settings, probe=_probe_kind("ready"))
    )
    assert widget.row_actions[0]["toggle"].text() == "启用"
    widget.row_actions[0]["toggle"].click()
    assert settings.servers()[0]["enabled"] is True
    assert widget.row_actions[0]["toggle"].text() == "停用"


# --------------------------------------------------------------- ④ 删除要确认
def test_delete_asks_first_and_does_nothing_when_the_answer_is_no(tmp_path, qapp):
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings))
    # tests/conftest.py 的 autouse 桩把 QMessageBox.question 换成返回 No：
    # 这正是「用户没点确定」的分支，一次点击之后清单必须一个字节都不动。
    widget.row_actions[0]["delete"].click()
    assert [item["serverId"] for item in settings.servers()] == ["srv"]
    # 新契约：这一步只**登记**待删对象，列表一个字节都不动（原来表格行数不动也是同一句）。
    assert widget.pending_delete == "srv"
    assert len(drawn_names(widget)) == 1, drawn_names(widget)


def test_the_delete_confirm_strip_defaults_to_cancel_and_deletes_when_confirmed(
    tmp_path, qapp
):
    """页内确认条：直接回车 = **不做**；只有在页内点「确认删除」才真的删。

    原来这条钉的是 `QMessageBox.question(defaultButton=No)`；2026-11-18 起那张框没了，
    同一个语义（默认方向永远是"不做"）落在 `inline_surface.InlineConfirmStrip` 的
    `on_return()` 上——所以用例改成按那一个键。
    """
    from PySide6.QtTest import QTest
    from PySide6.QtCore import Qt

    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings))

    widget.row_actions[0]["delete"].click()
    strip = widget.confirm_strip
    assert strip.is_open(), "删除的第一步必须是页内确认条"
    assert "不可撤销" in strip.text_label.text(), strip.text_label.text()

    # 直接回车 → 不做（默认方向是更安全的那一边）。
    QTest.keyClick(strip, Qt.Key.Key_Return)
    assert not strip.is_open()
    assert settings.servers() != [], "回车不该删掉任何一台服务器"
    assert len(drawn_names(widget)) == 1, drawn_names(widget)

    widget.row_actions[0]["delete"].click()
    widget.confirm_strip.confirm_button.click()
    assert settings.servers() == []
    # 新契约：删完之后那一行必须真的从列表里消失（判据从"表格行数归零"换成
    # "画出来的行名归空"——后者才证明行被清出去了，而不只是计数被减）。
    assert drawn_names(widget) == [], drawn_names(widget)
