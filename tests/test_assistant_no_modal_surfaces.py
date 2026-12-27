# -*- coding: utf-8 -*-
"""用户口径（原话）：**不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个页面里
显示、完成。**

所以这一层钉两件事，缺一不可：

1. **静态面**：`pet/assistant/**/*.py` 里不许再出现 `QMessageBox`，也不许出现
   `QDialog(...).exec()` 这类"模态 + 阻塞"的交互。扫描是 AST 的不是正则的——文档字符串里
   写着 `QMessageBox.question`（如 `pet/assistant/ai_settings.py` 里那句"危险动作的第一步是页内确认条，
   不是新窗口、不是 QMessageBox"）**不算**违规，正则会把那句话读成缺陷。
   **`QFileDialog` 明确豁免**：那是操作系统的选文件窗口，用户从别处挑一个文件进来，
   没有一个"页面内形态"能替代它（见报告 §保留项）。
2. **行为面**：原来每一处模态框改成页内形态之后，形态本身也要钉住——加服务器是页内展开的
   表单、删除会话与宽档变更是页内确认条、执行授权是这一行下面的确认条、
   Esc 只取消这次页内输入、失败写在页上、同一时刻只有一个页内面在开、
   并且不把页面撑宽（不引入新的横向滚动条）。

`_FROZEN_MODALS` 是"只许变少"的存量基线，**现在是空的**（W69-F3 收口）：最后两处
（`panel.py` 的会话删除框、`settings.py` 的执行授权确认框）都改成了页内确认条。空表不是
摆设：往里加一个文件（哪怕值写 0，等于给它开了一道只许变多的口子）就是这个用例红——
那是刻意设计，不是遗漏。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from PySide6.QtWidgets import QWidget

ASSISTANT_ROOT = Path(__file__).resolve().parent.parent / "pet" / "assistant"

#: 只许变少、不许变多的存量模态。**现在是空的**：`pet/assistant/` 全仓零模态。
_FROZEN_MODALS: dict[str, int] = {}

#: 唯一被豁免的"对话框"：操作系统的选文件窗口。
ALLOWED_DIALOG_CLASSES = {"QFileDialog"}


def _terminal(node) -> str:
    """`QDialog` / `agent_pages.QDialog` / `self.make_dialog` 的最后一段名字。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _dotted(node) -> str:
    """把一个表达式写成能比较的字符串（`self.dialog` / `dialog`）。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _is_modal_constructor(node) -> bool:
    """这个调用是不是"造一个模态框"（`QDialog(...)` / `XxxDialog(...)` / `xxx_dialog(...)`）。"""
    if not isinstance(node, ast.Call):
        return False
    name = _terminal(node.func)
    if not name or name in ALLOWED_DIALOG_CLASSES:
        return False
    if name == "QMessageBox":
        return True
    return name.endswith("Dialog") or name.endswith("_dialog")


def _dialog_bindings(tree) -> set[str]:
    """被赋成"某个模态框"的那些名字（`self.dialog` / `dialog` / `box`）。

    只认赋值右侧就是构造调用的形状；`QEventLoop()` 一类的 `loop.exec()` 因此天然不进集合
    ——那是事件循环，不是窗口。
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            if not _is_modal_constructor(value):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                dotted = _dotted(target)
                if dotted:
                    names.add(dotted)
        elif isinstance(node, ast.withitem):
            if not _is_modal_constructor(node.context_expr):
                continue
            optional = getattr(node, "optional_vars", None)
            dotted = _dotted(optional) if optional is not None else ""
            if dotted:
                names.add(dotted)
    return names


def _violations_of(path: Path) -> list[str]:
    """这个文件里的每一处模态违规，形如 `path:line detail`。"""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    dialogs = _dialog_bindings(tree)
    # 同一行上的 `QMessageBox.Icon` / `QMessageBox.ButtonRole` 算一处：按行去重。
    found: dict[int, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "QMessageBox" or alias.asname == "QMessageBox":
                    found.setdefault(node.lineno, "import QMessageBox")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[-1] == "QMessageBox":
                    found.setdefault(node.lineno, "import QMessageBox")
        elif isinstance(node, ast.Name) and node.id == "QMessageBox":
            found.setdefault(node.lineno, "QMessageBox")
        elif isinstance(node, ast.Call):
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr not in ("exec", "exec_"):
                continue
            receiver = func.value
            if _is_modal_constructor(receiver):
                found.setdefault(
                    node.lineno, f"{_terminal(receiver.func)}(...).exec()")
                continue
            dotted = _dotted(receiver)
            if dotted in dialogs or "dialog" in dotted.lower():
                found.setdefault(node.lineno, f"{dotted}.exec()")

    return [f"{path}:{line} {detail}" for line, detail in sorted(found.items())]


def _scan() -> dict[str, list[str]]:
    return {
        path.name: _violations_of(path)
        for path in sorted(ASSISTANT_ROOT.rglob("*.py"))
    }


# --------------------------------------------------------------- ① 静态面
def test_assistant_pages_have_no_message_box_and_no_blocking_dialog():
    """除 `QFileDialog` 外，`pet/assistant/` 里没有 `QMessageBox`、没有 `QDialog(...).exec()`。"""
    report = _scan()
    unexpected: list[str] = []
    for name, items in report.items():
        if not items:
            continue
        if name in _FROZEN_MODALS:
            # 冻结的两处只许变少（基线见模块文档），不许变多。
            assert len(items) <= _FROZEN_MODALS[name], (
                f"{name} 的模态框变多了：预算 {_FROZEN_MODALS[name]}，"
                f"现在 {len(items)}\n" + "\n".join(items))
            continue
        unexpected.extend(items)

    assert not unexpected, (
        "「肥鱼助手」页里又出现了模态交互（除 QFileDialog 外一律页内完成）：\n"
        + "\n".join(unexpected))


def test_the_frozen_baseline_is_empty():
    """冻结基线只能变小。**现在是空的**——再加回任何一处（含只写 0 的条目）= 重新开了口子。"""
    assert _FROZEN_MODALS == {}, (
        "冻结基线必须保持为空（`pet/assistant/` 已经零模态）："
        + repr(_FROZEN_MODALS))


def test_the_scanner_would_catch_the_shapes_this_batch_removed(tmp_path):
    """扫描器自身的反向守卫：认得出本批删掉的那两种形状（否则"绿"毫无意义）。"""
    samples = {
        "message_box.py": (
            "from PySide6.QtWidgets import QMessageBox\n"
            "def ask(parent):\n"
            "    return QMessageBox.question(parent, 't', 'm')\n"
        ),
        "dialog_exec.py": (
            "from PySide6.QtWidgets import QDialog\n"
            "class Fancy:\n"
            "    def __init__(self):\n"
            "        self.dialog = QDialog()\n"
            "    def run(self):\n"
            "        return self.dialog.exec()\n"
        ),
        "direct_exec.py": (
            "def open_it(widget):\n"
            "    AddServerDialog(widget).exec()\n"
        ),
        "factory_exec.py": (
            "def confirm(parent):\n"
            "    dialog = ask_confirm_dialog(parent)\n"
            "    return dialog.exec()\n"
        ),
        "file_dialog_is_allowed.py": (
            "from PySide6.QtWidgets import QFileDialog\n"
            "def pick(widget):\n"
            "    return QFileDialog.getOpenFileName(widget, 't')\n"
        ),
        "event_loop_is_not_a_dialog.py": (
            "from PySide6.QtCore import QEventLoop\n"
            "def wait(reply):\n"
            "    loop = QEventLoop()\n"
            "    reply.finished.connect(loop.quit)\n"
            "    loop.exec()\n"
        ),
    }
    expected = {
        "message_box.py": 2,  # 导入那一行 + 用到那一行
        "dialog_exec.py": 1,
        "direct_exec.py": 1,
        "factory_exec.py": 1,
        "file_dialog_is_allowed.py": 0,
        "event_loop_is_not_a_dialog.py": 0,
    }
    for name, source in samples.items():
        path = tmp_path / name
        path.write_text(source, encoding="utf-8")
        assert len(_violations_of(path)) == expected[name], (
            f"{name} 的判据不对：{_violations_of(path)}")


# --------------------------------------------------------------- ② 页内形态
@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _mcp_widget(tmp_path):
    """一台已经声明好的服务器 + 那一页的控件（判据层用真的 `McpSettings`）。"""
    from pet.assistant import agent_pages, mcp_settings

    settings = mcp_settings.McpSettings(tmp_path / "mcp.json")
    settings.upsert(mcp_settings.new_record(
        "srv", "Srv", {"kind": "stdio", "command": ["python"]}))
    return agent_pages.McpWidget(mcp_settings.McpPage(settings)), settings


def test_adding_a_server_expands_a_form_inside_the_same_page(tmp_path, qapp):
    """「添加服务器」= 同一页里展开的表单：不开第二扇窗、再点一次收起。"""
    from PySide6.QtWidgets import QApplication

    widget, _settings = _mcp_widget(tmp_path)
    before = set(QApplication.topLevelWidgets())

    widget.add_button.click()
    form = widget.add_form
    assert form.is_open(), "点「添加服务器」之后页内表单必须展开"
    assert form.form.parent() is widget.widget, "表单必须长在这一页里"
    assert form.form.isAncestorOf(form.json_text)
    assert set(QApplication.topLevelWidgets()) - before == set(), (
        "加服务器不许再开任何窗口")

    widget.add_button.click()
    assert not form.is_open(), "再点一次 = 收起（等于取消这次输入）"


def test_the_add_form_reports_failures_in_place_and_saves_without_a_window(tmp_path, qapp):
    """写不进去就说清为什么、面不收起；写进去了才收起，并且结果写在页面状态行上。"""
    widget, settings = _mcp_widget(tmp_path)
    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_JSON)

    form.json_text.setPlainText("{ 这不是 JSON")
    form.save_button.click()
    assert form.is_open(), "失败不许静默收起"
    assert "JSON" in form.problem_label.text(), form.problem_label.text()

    form.json_text.setPlainText(
        '{"mcpServers": {"fs": {"command": "npx", "args": ["-y", "@mcp/fs"]}}}')
    form.save_button.click()
    assert not form.is_open(), form.problem_label.text()
    assert [item["serverId"] for item in settings.servers()] == ["srv", "fs"]
    assert widget.list_rows.texts() == ["Srv（srv）", "fs（fs）"], widget.list_rows.texts()
    assert "已添加" in widget.status_label.text(), widget.status_label.text()


def test_esc_only_cancels_the_inline_input_and_leaves_the_page_open(tmp_path, qapp):
    """`Esc` = 取消这次页内输入（不是关整页）：页面还在，清单一个字节都没动。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    widget, settings = _mcp_widget(tmp_path)
    widget.widget.show()
    widget.open_add_form()
    widget.add_form.set_mode(widget.add_form.MODE_COMMAND)
    widget.add_form.server_id_edit.setText("half-typed")
    QTest.keyClick(widget.add_form.form, Qt.Key.Key_Escape)

    assert not widget.add_form.is_open(), "Esc 要收起这次输入"
    assert widget.widget.isVisible(), "Esc 不许把整页关掉"
    assert [item["serverId"] for item in settings.servers()] == ["srv"]
    assert widget.status_label.text() != ""


def test_enter_in_a_field_submits_the_form(tmp_path, qapp):
    """键盘语义：字段里直接回车 = 保存（多行 JSON 框里的回车仍是换行，它自己吃掉）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    widget, settings = _mcp_widget(tmp_path)
    widget.widget.show()
    widget.open_add_form()
    form = widget.add_form
    form.set_mode(form.MODE_COMMAND)
    form.server_id_edit.setText("entered")
    form.command_edit.setText("python -m x")

    QTest.keyClick(form.server_id_edit, Qt.Key.Key_Return)
    assert not form.is_open(), form.problem_label.text()
    assert "entered" in [item["serverId"] for item in settings.servers()]


def test_the_form_fields_are_in_one_tab_chain_in_reading_order(tmp_path, qapp):
    """`Tab` 走一条链：添加方式 → serverId → 标签 → 启动命令 → 保存 → 取消。"""
    from PySide6.QtCore import Qt

    widget, _settings = _mcp_widget(tmp_path)
    form = widget.add_form
    form.set_mode(form.MODE_COMMAND)

    order = []
    node = form.mode
    for _ in range(24):
        node = node.nextInFocusChain()
        if node is form.mode:
            break
        if node.focusPolicy() != Qt.FocusPolicy.NoFocus and not node.isHidden():
            order.append(node)
    wanted = [form.server_id_edit, form.label_edit, form.command_edit,
              form.save_button, form.cancel_button]
    positions = [order.index(item) for item in wanted if item in order]
    assert positions == sorted(positions), [type(item).__name__ for item in order]
    assert len(positions) == len(wanted), [type(item).__name__ for item in order]


def test_only_one_inline_surface_is_open_at_a_time(tmp_path, qapp):
    """同一时刻只有一张面：开表单会收起确认条，开确认条会收起表单。"""
    widget, _settings = _mcp_widget(tmp_path)

    widget.open_add_form()
    widget.row_actions[0]["delete"].click()
    assert widget.confirm_strip.is_open(), "删服务器的第一步是页内确认条"
    assert not widget.add_form.is_open(), "两张面不许同时开着"

    widget.add_button.click()
    assert widget.add_form.is_open()
    assert not widget.confirm_strip.is_open(), "两张面不许同时开着"


def test_the_delete_confirm_strip_keeps_its_default_safe_side(tmp_path, qapp):
    """页内确认条：直接回车 = **不做**（与旧框 `defaultButton=No` 同一个方向）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    widget, settings = _mcp_widget(tmp_path)
    widget.widget.show()
    widget.row_actions[0]["delete"].click()
    strip = widget.confirm_strip
    assert strip.is_open()
    assert "不可撤销" in strip.text_label.text(), strip.text_label.text()
    # `focusWidget()` 读的是"谁被要求拿焦点"（不依赖窗口是否被激活，offscreen 也稳）：
    assert strip.focusWidget() is strip.cancel_button, "焦点落在「取消」上（键盘第一步就能退出）"

    QTest.keyClick(strip, Qt.Key.Key_Return)
    assert not strip.is_open()
    assert [item["serverId"] for item in settings.servers()] == ["srv"], (
        "直接回车不许删掉任何东西")

    widget.row_actions[0]["delete"].click()
    widget.confirm_strip.confirm_button.click()
    assert settings.servers() == []


def test_neither_inline_surface_widens_the_page(tmp_path, qapp):
    """页内面按**页面可用宽度**折行，不反过来把页面撑宽（否则就是新的横向滚动条）。

    484 是这一页在最小窗（860）下的正文宽度（`settings_host` 的几何：940 − 2×12 − 200 侧栏
    − 152 导航 = 564；最小窗 860 那一档 = 636 − 152 = 484）。两个面都必须在它之内。
    """
    widget, _settings = _mcp_widget(tmp_path)
    closed = widget.widget.minimumSizeHint().width()

    widget.open_add_form()
    with_form = widget.widget.minimumSizeHint().width()
    widget.add_form.form.dismiss()

    # 没有空格可断的正文（一条长 URL）是最容易把页面撑宽的形状。
    widget.confirm_strip.ask("https://example.test/" + "a" * 180)
    with_strip = widget.widget.minimumSizeHint().width()

    for value in (closed, with_form, with_strip):
        assert value <= 484, (closed, with_form, with_strip)


# --------------------------------------------------------------- ③ 模式位
class _ChipHost(QWidget):
    """最小宿主：真的 `Config` + 真的 chip/弹层，其余全由 `ModeChipMixin` 提供。"""

    def __init__(self, config) -> None:
        super().__init__()
        self.config = config
        self.chip = self._build_mode_chip(self)

    def refresh_status(self) -> None:
        return None


def _mode_host(tmp_path):
    from pet.assistant.mode_chip import ModeChipMixin
    from pet.config import Config

    class Host(ModeChipMixin, _ChipHost):
        pass

    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", "pipe")
    config.set("assistant_harness_exec_tier", "read-only")
    return config, Host(config)


def test_the_wide_tier_is_confirmed_in_place_not_in_a_window(tmp_path, qapp):
    """选宽档的第二步就在输入区那块弹层里：三行收起，换成后果清单 + 确认/取消。"""
    from PySide6.QtWidgets import QApplication

    config, host = _mode_host(tmp_path)
    before = set(QApplication.topLevelWidgets())
    host.open_mode_menu()

    assert host.choose_mode("host-auto") is False, "没确认之前一个字节都不写"
    menu = host.mode_menu()
    assert menu.confirming() == "host-auto"
    assert menu.confirm_strip.is_open(), "确认要摆在这一页里"
    assert set(QApplication.topLevelWidgets()) - before <= {menu}, (
        "除了这块既有的本地弹层，不许新开窗口")
    body = menu.confirm_strip.text_label.text()
    assert "工作区外" in body and "不是 OS 沙箱" in body, body
    assert "逐条问" in body, body
    assert not any(button.isVisible() for button in menu.buttons().values()), (
        "第二步只留后果清单，三行档位要收起")
    assert menu.focusWidget() is menu.confirm_strip.cancel_button, (
        "焦点落在「取消」上：键盘用户第一步就能退出")
    assert config.get("assistant_harness_exec_tier") == "read-only"
    assert config.get("assistant_harness_approval") == "ask"


def test_esc_cancels_the_mode_confirmation_and_changes_nothing(tmp_path, qapp):
    """`Esc` 只取消这一次确认：弹层收起、页面还在、两个旋钮一个都没动。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    config, host = _mode_host(tmp_path)
    host.show()
    host.open_mode_menu()
    assert host.choose_mode("host-auto") is False
    QTest.keyClick(host.mode_menu(), Qt.Key.Key_Escape)

    assert not host.mode_menu().isVisible(), "Esc 要关掉这块弹层"
    assert host.mode_menu().confirming() == "", "下一步再打开要回到第一步"
    assert host.isVisible(), "Esc 不许把整页关掉"
    assert config.get("assistant_harness_exec_tier") == "read-only"
    assert config.get("assistant_harness_approval") == "ask"


def test_confirming_in_place_writes_both_knobs(tmp_path, qapp, monkeypatch):
    """页内点「确认改成…」并收到配置服务回执，才写本机两键。"""
    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_harness_config_wire import FakeConfigService, _connection

    config, host = _mode_host(tmp_path)
    connection = _connection(FakeConfigService())
    monkeypatch.setattr(host, "_config_link", lambda: HarnessConfigLink(lambda: connection))
    host.open_mode_menu()
    assert host.choose_mode("host-auto") is False
    host.mode_menu().confirm_strip.confirm_button.click()
    assert host.wait_for_mode(5.0), host.mode_notice()
    assert host.mode_outcome() is True, host.mode_notice()

    assert config.get("assistant_harness_exec_tier") == "host-auto"
    assert config.get("assistant_harness_approval") == "allow"
    assert not host.mode_menu().isVisible(), "确认之后弹层收起"


def test_the_mode_confirmation_never_widens_beyond_the_page(tmp_path, qapp):
    """确认正文的折行宽度跟着页面走：页面只有 300 宽时，正文不许超过它。"""
    config, host = _mode_host(tmp_path)
    host.resize(300, 400)
    host.open_mode_menu()
    assert host.choose_mode("host-auto") is False
    label = host.mode_menu().confirm_strip.text_label
    assert label.width() <= 300 or label.maximumWidth() <= 300, (
        label.width(), label.maximumWidth())


# --------------------------------------------------------------- ④ 模块边界
def test_the_pages_module_still_imports_without_pulling_in_qt():
    """`agent_pages` 顶层不碰 Qt 这条没有变：新增的页内面在用到时才 import。

    为什么值得钉：本批把"确认/表单"的控件挪进了 `inline_surface`（那一份顶层 import
    Qt）。`agent_pages` 一旦在顶层把它 import 进来，"这一页能被没有窗口系统的进程读出来"
    这条就悄悄没了，而且不会有任何报错提醒。
    """
    import subprocess
    import sys

    root = ASSISTANT_ROOT.parent.parent
    probe = (
        "import sys; import pet.assistant.agent_pages; "
        "print('PySide6' in sys.modules)"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], cwd=str(root),
        capture_output=True, text=True, timeout=180,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith("False"), (
        f"agent_pages 顶层把 Qt 拉进来了：{done.stdout!r} {done.stderr!r}")

# --------------------------------------------- ⑤ 最后两处模态（W69-F3，台账 F3）
class _DeleteHost(QWidget):
    """最小宿主：真确认条 + 真的"删哪一条"记账，其余全由面板协议提供。

    面板那一侧的真流程（`delete_session` → 确认条 → `_delete_session_now`）由
    `tests/test_assistant_panel.py::test_session_delete_asks_in_page_and_deletes_only_after_the_in_page_yes` 端到端
    钉住；这里只钉确认条这一层：摆在哪里、默认哪一边、键怎么走、确认之后交给谁。
    """

    def __init__(self) -> None:
        from PySide6.QtWidgets import QLabel, QVBoxLayout

        super().__init__()
        self.deleted: list[str] = []
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("会话清单"))
        # 与面板同一套属性名：`request()` 从这里取那条确认条。
        self.session_delete_confirm = _session_delete().attach(self, layout, self)

    def ask_delete(self, session_id: str, title: str) -> bool:
        """面板那两步的等价物：先记下"删哪一条"，再摆出确认条。"""
        self._pending_delete_session = session_id
        return _session_delete().request(self, title)

    def _delete_session_now(self, session_id: str) -> bool:
        self.deleted.append(session_id)
        return True


def _session_delete():
    from pet.assistant import session_delete_confirm

    return session_delete_confirm


def test_deleting_a_session_asks_in_the_page_and_never_in_a_window(qapp):
    """删会话的第一步是**主区里的一条确认条**：不开窗口、不删任何东西、默认不删。"""
    from PySide6.QtWidgets import QApplication

    before = set(QApplication.topLevelWidgets())
    host = _DeleteHost()
    before.add(host)

    assert host.ask_delete("归档", "归档") is False, "摆条那一次什么都不删"
    strip = host.session_delete_confirm
    assert strip.is_open(), "点删除要先摆出页内确认条"
    assert host.isAncestorOf(strip), "确认条必须长在这一页里（不是另一扇窗口）"
    assert set(QApplication.topLevelWidgets()) - before == set(), (
        "删会话不许再开任何窗口")
    assert host.deleted == [], "还没确认就删东西 = 把老毛病换了个地方"
    assert "归档" in strip.text_label.text(), strip.text_label.text()
    assert "不能恢复" in strip.text_label.text(), strip.text_label.text()

    strip.confirm_button.click()
    assert host.deleted == ["归档"], "确认之后才真删，而且删的就是那一条"


def test_the_session_strip_defaults_to_dont_delete_on_both_keys(qapp):
    """键盘语义：焦点在「不删」上，直接回车与 `Esc` 都是**不删**（与旧框 `defaultButton=No` 同向）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    for key in (Qt.Key.Key_Return, Qt.Key.Key_Escape):
        host = _DeleteHost()
        assert host.ask_delete("归档", "归档") is False
        strip = host.session_delete_confirm
        assert strip.focusWidget() is strip.cancel_button, "焦点在「不删」上"
        assert strip.cancel_button.text() == "不删"
        assert strip.confirm_button.isDefault() is False

        QTest.keyClick(strip, key)
        assert not strip.is_open(), f"{key} 要收起这次确认"
        assert host.deleted == [], f"{key} 不许删掉任何东西"


def test_cancelling_the_session_strip_forgets_the_target(qapp):
    """「不删」之后目标就忘掉：再点确认也不会删上一次那一条（不许留着旧目标）。"""
    host = _DeleteHost()
    assert host.ask_delete("归档", "归档") is False
    host.session_delete_confirm.cancel_button.click()
    assert not host.session_delete_confirm.is_open()
    assert getattr(host, "_pending_delete_session", "") == ""
    host.session_delete_confirm.confirm()
    assert host.deleted == []


def test_the_settings_page_has_no_confirm_strip_because_the_knob_moved_to_the_top_bar(
        tmp_path, qapp):
    """B3 改写（原文是这一页里四条「免确认执行的页内确认条」用例）。

    规格 §2.5 #24/#27 的裁决：`chat_agent_exec_trust_mode` 那一行、它的页内确认条与
    「已生效：…」一起从设置页删除——确认**必须贴在能被改变的那个控件旁边**，而那个控件
    现在只有顶栏那枚权限按钮一处。所以这一页的状态是"既没有确认条，也没有任何窗口"：

    * 没有 `trust_confirm` 这个面（原属性不存在了）；
    * 操作页面上任何控件都不会新增顶层窗口（不是把确认挪去了另一扇窗）；
    * 顶栏那条确认链仍在，并且是页内形态 —— 由本文件的
      `test_esc_cancels_the_mode_confirmation_and_changes_nothing` 与
      `test_confirming_in_place_writes_both_knobs` 守着。
    """
    from PySide6.QtWidgets import QApplication

    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.config import Config

    cfg = Config(base=tmp_path)
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert not hasattr(drawer, "trust_confirm"), "设置页不再有执行授权确认条"
        assert "chat_agent_exec_trust_mode" not in drawer.rows
        before = set(QApplication.topLevelWidgets())
        drawer.show()
        # 2026-11-30：`assistant_harness_engine` 那一行删了（键保留读取），所以这里只点
        # 仍在页上的工具总开关；再点已删行会 KeyError，而不是验到"不许开窗"。
        for key in ("chat_agent_tools",):
            drawer.rows[key].click()
            drawer.rows[key].click()
        drawer.groups[2].set_detail_open(True)
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        assert set(QApplication.topLevelWidgets()) - before == set(), (
            "设置页的控件操作不许开出任何窗口")
    finally:
        drawer.deleteLater()


def test_the_session_delete_button_is_the_only_danger_action(qapp):
    """「删除」是**永久删除**（没有回收站），所以它是唯一那枚 danger；默认焦点仍在「不删」。

    `action_button(danger=True)` 改前零消费者（审批的「拒绝」已回到 secondary）：这一条
    把它接到真正不可撤销的那一个动作上，同时钉住"拒绝/停止/撤销不许染红"。
    """
    host = _DeleteHost()
    assert host.ask_delete("归档", "归档") is False
    strip = host.session_delete_confirm
    confirm = strip.confirm_button
    try:
        assert confirm.text() == "删除"
        assert confirm.property("decisionAction") is True
        assert confirm.property("danger") is True, "永久删除必须走 danger 这一档"
        assert confirm.property("primary") in (None, False), (
            "两档同时为真 = 双真值，视觉到底按哪一条说不清")
        # 默认安全侧没变：焦点在「不删」，回车与 Esc 都不删
        assert strip.focusWidget() is strip.cancel_button
        assert confirm.isDefault() is False
        assert confirm.height() == strip.cancel_button.height()
    finally:
        strip.dismiss()

    # 其他"不做"的动作不许用 danger
    from pet.chat import question_card as qc_mod
    from pet.assistant.inline_surface import InlineConfirmStrip

    neutral = InlineConfirmStrip()
    try:
        assert neutral.confirm_button.property("danger") in (None, False), (
            "普通确认条不是永久删除，不许染红")
    finally:
        neutral.deleteLater()
    prompt = qc_mod.QuestionPrompt(question_id="q:d", question_revision=1, identity={},
                                   question="用哪个？", options=("甲",), default_answer="甲",
                                   expires_at="")
    card = qc_mod.QuestionCard(prompt)
    try:
        assert card._skip.property("danger") in (None, False), "「先不回答」不是危险动作"
        for option in card._options:
            assert option.property("danger") in (None, False), "选项不是危险动作"
    finally:
        card.deleteLater()
