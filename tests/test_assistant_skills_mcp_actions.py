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
import os
import threading
import time
from pathlib import Path

import pytest

from PySide6.QtCore import QObject, QTimer, Signal

from pet.assistant import agent_pages, mcp_settings, skill_catalog


def _settle(predicate=None, ms=5000):
    """泵事件直到 ``predicate()`` 为真（或到点）。**

    为什么不用 `widget.wait_for_probe()`：这条判据要在**改前**也能跑出结论（改前那次点击
    是同步的，predicate 当场就真），于是"摘掉修复"留下的是一句断言失败，而不是一个
    不存在的 API。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate is None or predicate():
            return True
        time.sleep(0.005)
    return bool(predicate is None or predicate())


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
            "degraded": {
                "status": "degraded", "toolCount": 2,
                "reason": "tool 'delete_all' rejected: not in the server's list",
                "problems": ["tool 'delete_all' rejected: not in the server's list"],
            },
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


def _real_skills_widget(tmp_path, *, compact=False):
    root = tmp_path / "skills"
    _skill_file(root / "alpha", "alpha")
    catalog = skill_catalog.SkillCatalog(tmp_path / "skills.json", [("user", root)])
    return agent_pages.SkillsWidget(skill_catalog.SkillsPage(catalog), compact=compact)


@pytest.mark.parametrize("raw", [
    b'{"disabled": ["alpha"', b"\xff", b"[]", b'{"disabled": [42]}',
    b'{"disabled": [], "other": NaN}', b'{"modelDisabled": "alpha"}',
])
def test_a_corrupt_skill_state_is_unknown_and_refuses_toggling(tmp_path, qapp, raw):
    path = tmp_path / "skills.json"
    path.write_bytes(raw)
    widget = _real_skills_widget(tmp_path)
    action = widget.row_actions[0]
    reason = widget.page.set_enabled("alpha", False)

    assert (action["row"].status, action["row"].enabled) == ("state_unknown", False)
    assert not action["toggle"].isEnabled()
    assert reason and str(path) in reason
    assert path.read_bytes() == raw


def test_compact_skills_page_shows_the_corrupt_state_path(tmp_path, qapp):
    path = tmp_path / "skills.json"
    path.write_bytes(b"not JSON")
    widget = _real_skills_widget(tmp_path, compact=True)
    widget.widget.show()
    qapp.processEvents()

    assert widget.summary.isVisible()
    assert "启停记录" in widget.summary.text()
    assert str(path) in widget.summary.text()


def test_skill_state_replace_failure_leaves_a_visible_receipt_and_no_temp(
    tmp_path, qapp
):
    path = tmp_path / "skills.json"
    raw = b'{"disabled": ["alpha"]}'
    path.write_bytes(raw)
    widget = _real_skills_widget(tmp_path, compact=True)
    action = widget.row_actions[0]
    widget.widget.show()
    qapp.processEvents()

    if os.name == "nt":
        with path.open("rb"):
            action["toggle"].click()
    else:
        import errno
        from unittest.mock import patch

        with patch("os.replace", side_effect=PermissionError(errno.EACCES, "blocked")):
            action["toggle"].click()

    assert (path.read_bytes(), list(tmp_path.glob("*.tmp"))) == (raw, [])
    assert widget.status_label.isVisible()
    assert "没改成" in widget.status_label.text()
    assert str(path) in widget.status_label.text()
    assert action["toggle"].text() == "启用"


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


@pytest.mark.parametrize("shape", ["servers", "list", "single"])
def test_enabled_mcp_import_is_saved_and_reported_as_disabled(tmp_path, qapp, shape):
    path = tmp_path / "mcp.json"
    probes = []
    widget = agent_pages.McpWidget(
        mcp_settings.McpPage(_mcp_settings(tmp_path), probe=probes.append)
    )
    record = {
        "serverId": "imported",
        "enabled": True,
        "transport": {"kind": "http", "url": "https://example.test/mcp"},
    }
    documents = {"servers": {"servers": [record]}, "list": [record], "single": record}
    widget.add_button.click()
    form = widget.add_form
    form.set_mode(form.MODE_JSON)
    form.json_text.setPlainText(json.dumps(documents[shape]))
    form.save_button.click()

    assert not form.is_open(), form.problem_label.text()
    saved = json.loads(path.read_text(encoding="utf-8"))["servers"][0]
    probed = [(row["serverId"], row["enabled"]) for call in probes for row in call["servers"]]
    assert ("默认关着" in widget.status_label.text(), saved["enabled"], probed) == (
        True, False, [],
    )
    widget.row_actions[0]["toggle"].click()
    assert probes and all(item["servers"][0]["enabled"] for item in probes)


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
        assert settings.set_enabled("srv", True) is None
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
    widget.row_actions[0]["toggle"].click()
    assert widget.wait_for_probe(), "启用那次的探测没有在预算内回来"
    widget.row_actions[0]["test"].click()
    # 连接在 worker 上跑（第 1 条）：结果回来才落行——这里等它落定，判据本身没变。
    assert widget.wait_for_probe(), "探测没有在预算内回来"
    assert len(drawn_names(widget)) == 1, drawn_names(widget)
    # 结果落在这一行的**次行**上（`_ListRow.meta_label`），并带「测试：」这个键——
    # 原来是第 4 格的那段说明文字，B6 把它并进了同一行的次行。
    meta = widget.list_rows.rows[0].meta_label.text()
    assert "测试：" in meta, meta
    assert "鉴权失败" in meta, meta
    assert "鉴权失败" in widget.status_label.text()


# ------------------------------------------------- ① 慢服务器不许按住界面（2026-12-05）
def test_a_slow_probe_never_freezes_the_window(tmp_path, qapp):
    """审计榜第 1 条：握手**不在 GUI 线程**上跑，测试期间界面照常处理事件。

    手前实测：点「启用」3.08 秒、点「测试连接」4.09 秒，期间 20ms 定时器 **0 次**触发，
    整个窗口不能换页、不能点别的。两条判据各咬一半：

    * 探针跑在**非 GUI 线程**上（记下它自己的线程对象，与主线程比较）；
    * 它还没回来时事件循环照样转：20ms 心跳在 1 秒里累积触发十几次，而这一行已经
      写着「正在测试…」，按钮也已经变成「取消」。
    """
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    release = threading.Event()
    threads = []

    def slow(declaration):
        threads.append(threading.current_thread())
        assert release.wait(30), "夹具：探针没有被放行"
        return _probe_kind("ready")(declaration)

    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings, probe=slow))
    try:
        widget.row_actions[0]["toggle"].click()        # 启用 → 起一次真连接
        assert widget.row_actions[0]["test"].text() == "取消", widget.row_actions[0]["test"].text()
        assert "正在测试" in widget.status_label.text(), widget.status_label.text()
        ticks = []
        timer = QTimer(widget.widget)
        timer.setInterval(20)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        timer.stop()
        assert threads, "探针根本没有跑起来"
        assert threads[0] is not threading.main_thread(), "探针跑在了 GUI 线程上：界面会冻住"
        assert not release.is_set()
        assert len(ticks) >= 10, (
            f"探针在跑的时候界面不处理事件：20ms 心跳只触发 {len(ticks)} 次")
        assert widget.row_actions[0]["test"].text() == "取消", widget.row_actions[0]["test"].text()
    finally:
        release.set()
        assert _settle(lambda: "srv" in widget.test_texts, ms=5000), "放行之后结果没有回来"
    assert widget.test_texts["srv"].startswith("通了")


def test_one_click_probes_once(tmp_path, qapp):
    """一次操作只连一遍：改前一次点击会连 3 次（按钮 1 次 + `refresh` 1 次 + 每行
    `describe` 又 1 次），慢服务器上就是 3 倍的等待。

    连接在 worker 上跑（审计榜第 1 条）：一次点击的判据是"点下去只起一次连接、它落定
    之后也只有一次"，所以每一步都**等那一次落定**再数——还在跑的时候那一行写着「取消」，
    对着它点下去是取消这一次，不是再连一次（那正是这条用例第一版误报 0 次的原因）。
    """
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    calls = []

    def probe(declaration):
        calls.append(declaration)
        return _probe_kind("ready")(declaration)

    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings, probe=probe))
    widget.row_actions[0]["toggle"].click()          # 启用
    assert _settle(lambda: len(calls) >= 1, ms=2000), "点「启用」没有起一次连接"
    assert widget.wait_for_probe(), "启用那次的探测没有在预算内回来"
    assert len(calls) == 1, f"启用一次却连了 {len(calls)} 次"
    calls.clear()
    assert widget.row_actions[0]["test"].text() == agent_pages.McpWidget.TEST_BUTTON
    widget.row_actions[0]["test"].click()            # 测试连接
    assert _settle(lambda: len(calls) >= 1, ms=2000), "点「测试连接」没有起一次连接"
    assert widget.wait_for_probe(), "「测试连接」那次的探测没有在预算内回来"
    assert len(calls) == 1, f"点一次「测试连接」却连了 {len(calls)} 次"


def test_the_page_stops_saying_it_is_testing_once_the_probe_lands(tmp_path, qapp):
    """整体探测（进页 / 启停触发）也有结局：结果回来了，状态行不许还挂着「正在测试…」。

    改前只有"哪一行按的"那条路会重写状态行：进页与启停那两次落定之后，那一行仍写着
    「正在测试…（可以取消）」——屏幕上说还有一次测试在跑，其实它早就回来了。
    """
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    assert settings.set_enabled("srv", True) is None
    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings, probe=_probe_kind("ready")))
    assert "正在测试" in widget.status_label.text(), widget.status_label.text()
    assert widget.wait_for_probe(), "进页那次的探测没有在预算内回来"
    entry = widget.status_label.text()
    assert "正在测试" not in entry, entry
    assert entry.startswith("srv：通了"), entry

    widget.row_actions[0]["toggle"].click()           # 停用：没有可连的东西
    widget.row_actions[0]["toggle"].click()           # 再启用：整次探测带前一句话
    assert "正在测试" in widget.status_label.text(), widget.status_label.text()
    assert widget.wait_for_probe(), "启用那次的探测没有在预算内回来"
    toggled = widget.status_label.text()
    assert "正在测试" not in toggled, toggled
    assert toggled.startswith("srv：通了"), toggled


def test_a_running_test_can_be_cancelled_without_waiting(tmp_path, qapp):
    """「正在测试…」必须可取消：点了「取消」界面立刻回来，迟到的结果不再改这一行。"""
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    assert settings.set_enabled("srv", True) is None
    release = threading.Event()

    def slow(declaration):
        if not release.wait(30):
            raise RuntimeError("夹具：探针没有被放行")
        return _probe_kind("ready")(declaration)

    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings, probe=slow))
    assert "正在测试" in widget.status_label.text(), widget.status_label.text()
    assert widget.row_actions[0]["test"].text() == "取消", widget.row_actions[0]["test"].text()
    widget.row_actions[0]["test"].click()             # 这一枚现在写着「取消」
    assert "已取消测试" in widget.status_label.text(), widget.status_label.text()
    assert widget.row_actions[0]["test"].text() == "测试连接"
    release.set()
    deadline = time.monotonic() + 1.0                  # 让迟到的那次结果真的回来
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert "srv" not in widget.test_texts, f"取消之后还被写回了结果：{widget.test_texts}"
    assert "未连过" in widget.list_rows.rows[0].meta_label.text()


# ------------------------------------------------- ② 部分可用不许先说「通了」（2026-12-05）
def test_a_partly_usable_server_never_starts_with_it_connected(tmp_path, qapp):
    """审计榜第 6 条：引擎 `degraded`（有一项工具被拒）时，**首句**就说缺什么。

    改前首句是「通了：它答上了这一轮握手，工具清单也拿到了」，缺的那一项只在括号里的
    英文里出现——用户要找的可能恰是缺的那个。
    """
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    assert settings.set_enabled("srv", True) is None
    page = mcp_settings.McpPage(settings, probe=_probe_kind("degraded"))
    result = page.test_connection("srv")
    assert result["text"].startswith("连上了，但有 1 个工具不可用"), result["text"]
    assert not result["text"].startswith("通了"), result["text"]
    assert result["verdict"] == mcp_settings.TEST_DEGRADED, result
    assert "delete_all" in result["text"], "缺的是哪一项不许吞掉"

    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings, probe=_probe_kind("degraded")))
    assert widget.wait_for_probe(), "进页那次的探测没有在预算内回来"
    assert widget.row_actions[0]["test"].text() == agent_pages.McpWidget.TEST_BUTTON
    widget.row_actions[0]["test"].click()
    # `test_texts` 在进页那一次就已经有这一台了：判据必须是"这一次真的落定"，
    # 否则读到的还是上一句话（"srv" in test_texts 当场就真，等不到任何东西）。
    assert widget.wait_for_probe(), "「测试连接」那次的探测没有在预算内回来"
    assert widget.status_label.text().startswith("srv：连上了，但有 1 个工具不可用"), (
        widget.status_label.text())
    meta = widget.list_rows.rows[0].meta_label.text()
    assert "连上了，但有 1 个工具不可用" in meta, meta
    assert "测试：通了" not in meta, meta


def test_a_previous_test_result_is_marked_as_previous_once_the_server_is_off(
    tmp_path, qapp,
):
    """停用之后留在那一行的是**过去**的结果：不许当成"现在通了"（审计榜第 6 条同一条）。"""
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    widget = agent_pages.McpWidget(
        mcp_settings.McpPage(settings, probe=_probe_kind("ready"))
    )
    widget.row_actions[0]["toggle"].click()           # 启用
    _settle(lambda: "srv" in widget.test_texts, ms=500)
    assert "测试：通了" in widget.list_rows.rows[0].meta_label.text()
    widget.row_actions[0]["toggle"].click()           # 停用
    meta = widget.list_rows.rows[0].meta_label.text()
    assert "上次测试：通了" in meta, meta
    assert "测试：通了 " not in meta and not meta.endswith("测试：通了"), meta


def test_disabled_mcp_cannot_start_a_connection_test(tmp_path, qapp):
    settings = _mcp_settings(tmp_path)
    assert settings.upsert(mcp_settings.new_record(
        "srv", "停用服务器", {"kind": "stdio", "command": ["not-run"]},
    )) is None
    probes = []
    page = mcp_settings.McpPage(settings, probe=probes.append)
    widget = agent_pages.McpWidget(page)
    button = widget.row_actions[0]["test"]
    button.click()

    assert (button.isEnabled(), probes) == (False, [])
    assert "停用" in button.toolTip() and "启用后才能测试" in button.toolTip()
    assert "启用后才能测试" in widget.list_rows.rows[0].widget.toolTip()

    result = page.test_connection("srv")
    assert result["ok"] is False
    assert "没有发起连接" in result["text"] and "停用" in result["text"]
    assert not probes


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


# ------------------------------------------- F-10 探测结果只归发起时的那一份声明
def _enabled_srv_settings(tmp_path: Path) -> tuple[mcp_settings.McpSettings, Path]:
    settings = _mcp_settings(tmp_path)
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}
    ))
    assert settings.set_enabled("srv", True) is None
    return settings, settings.store_path


def test_a_late_probe_result_never_lands_on_an_externally_changed_declaration(
    tmp_path, qapp,
):
    """探测在路上时 mcp.json 被外部写者改了：旧声明那份结果不许记到新声明头上。"""
    settings, path = _enabled_srv_settings(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def slow(declaration):
        started.set()
        assert release.wait(30), "夹具：探针没有被放行"
        return _probe_kind("ready")(declaration)

    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings, probe=slow))
    assert started.wait(2), "探针没有跑起来"
    external = mcp_settings.McpSettings(path)
    changed = mcp_settings.new_record(
        "srv", "Renamed", {"kind": "stdio", "command": ["python", "-m", "other"]}
    )
    changed["enabled"] = True
    assert external.upsert(changed) is None
    release.set()
    assert widget.wait_for_probe(), "探测没有在预算内落定"
    meta = widget.list_rows.rows[0].meta_label.text()
    assert "就绪" not in meta, f"旧声明的结果冒充了新声明的状态：{meta}"
    assert "未连过" in meta, meta
    assert "srv" not in widget.test_texts, widget.test_texts


def test_a_late_probe_result_after_cancel_is_dropped_and_normal_replay_still_works(
    tmp_path, qapp,
):
    """取消 / 作废之后，同一份声明的迟到结果也不许记账；正常落定仍然可以重放。"""
    settings, _path = _enabled_srv_settings(tmp_path)
    page = mcp_settings.McpPage(settings, probe=_probe_kind("ready"))
    request = page.begin_probe()
    assert request is not None
    key, generation = request["declarationKey"], request["generation"]
    envelope = page.run_probe(request)
    assert envelope["declarationKey"] == key and envelope["generation"] == generation
    payload = envelope["payload"]
    # 正常成功：结果按发起时的声明键与代次记账，重放得到那一行状态。
    assert page.observe(payload, declaration_key=key, generation=generation) is True
    ready = page.rows_without_probing()[0]
    assert ready["status"] == "ready" and ready["toolCount"] == 2, ready

    # 取消 / 声明作废之后，再拿同一份结果来记账就是迟到结果：不覆盖已有记录。
    page.invalidate_probe()
    late = {"servers": [{"serverId": "srv", "status": "error", "reason": "迟到"}]}
    assert page.observe(late, declaration_key=key, generation=generation) is False
    assert page.rows_without_probing()[0]["status"] == "ready"


def test_a_failed_probe_is_recorded_only_for_the_declaration_that_started_it(
    tmp_path,
):
    """正常失败：同声明只记一次错误；换声明之后旧错误也失效。"""
    settings, _path = _enabled_srv_settings(tmp_path)
    page = mcp_settings.McpPage(settings)
    request = page.begin_probe()
    assert request is not None
    key, generation = request["declarationKey"], request["generation"]
    assert page.observe(
        error="RuntimeError: boom", declaration_key=key, generation=generation
    ) is True
    rows = page.rows_without_probing()
    assert rows[0]["status"] == "unknown", rows
    assert "boom" in rows[0]["reasonDetail"] or "boom" in rows[0]["reasonText"], rows[0]

    settings.upsert({
        **mcp_settings.new_record(
            "srv", "Srv", {"kind": "stdio", "command": ["python", "-m", "changed"]}
        ),
        "enabled": True,
    })
    stale_rows = page.rows_without_probing()
    assert "boom" not in stale_rows[0]["reasonDetail"], stale_rows[0]
    assert stale_rows[0]["status"] == "unknown", stale_rows[0]


def test_editing_an_enabled_server_while_probing_drops_the_inflight_result(
    tmp_path, qapp,
):
    """探测在路上时用户在页内**编辑**了这台启用中的服务器：旧结果不许落到编辑后的新状态上。

    与「外部改写 mcp.json」那条不同：这里走的是页内真实编辑路径（`McpWidget._update` →
    `update_server` → `cancel_probe` + `forget_observation`），编辑本身就把在飞的这次探测作废。
    """
    settings, _path = _enabled_srv_settings(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def slow(declaration):
        started.set()
        assert release.wait(30), "夹具：探针没有被放行"
        return _probe_kind("ready")(declaration)

    widget = agent_pages.McpWidget(mcp_settings.McpPage(settings, probe=slow))
    assert started.wait(2), "探针没有跑起来"
    record = settings.server("srv")
    assert record is not None
    # 页内编辑：改启动命令（声明随之改变）。编辑这条路径自己作废在飞的探测。
    assert widget._update(record, target={"command": ["python", "-m", "other"]}) is None
    release.set()
    assert widget.wait_for_probe(), "探测没有在预算内落定"
    meta = widget.list_rows.rows[0].meta_label.text()
    assert "就绪" not in meta, f"编辑前的旧结果覆盖了编辑后的状态：{meta}"
    assert "srv" not in widget.test_texts, widget.test_texts
