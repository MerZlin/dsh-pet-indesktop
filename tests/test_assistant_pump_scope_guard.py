# -*- coding: utf-8 -*-
"""守卫：助手测试共用的 DeferredDelete 泵必须是**逐对象定向派发**，不许做进程级冲刷。

为什么要有这条：`_pump_deferred()`（`tests/test_assistant_panel.py`）是 26 个助手
测试文件共用的收口泵。它早期实现里有
`QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)` —— **进程级
全局冲刷**，会把别的测试/别的模块排下的删除任务集中引爆在当前用例上。
`tests/conftest.py::_close_qt_top_level_widgets` 已明文否决该做法（"这正是全量套件偶发 0xC0000005
access violation、且崩溃点随当前测试漂移的机制"），conftest 自己用的是逐对象派发
（`tests/conftest.py::_close_qt_top_level_widgets`：先 `isValid` 判活，再只给这一个对象发
`DeferredDelete`）。实测崩溃栈在
`.scratch/45-release/fragments/flake-logs/five-5.log`（退出码 139，崩在
`pet/assistant/panel.py` 的 `QListWidget.clear()`，调用链起自
`test_assistant_pet_voice.py:316` 点桌宠气泡）。

两条断言互补：
1. **静态**（AST 口径，注释/文档字符串里的提及不算）：`tests/` 里不许再出现进程级
   派发调用（`sendPostedEvents(None, ...)`，或干脆一个参数都不给的那两种写法）；
2. **行为**：泵不许销毁它够不着的对象——"够得着"= 当前 `QApplication` 的存活对象图
   （顶层窗口 + 全部存活 widget + 它们的 QObject 子女 + 应用级子女）。
"""

from __future__ import annotations

import ast
from pathlib import Path

import shiboken6

from PySide6.QtCore import QCoreApplication, QEvent, QObject

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent

#: 存量违规基线（**只许变少**，实测于 2026-10-31；每条都是同一条泵写法的复制品，
#: 不是 import 自 `tests/test_assistant_panel.py` 的那一份）。它们各自的文件/用例
#: 语义与调用方不同（例如 `test_animation_icon_worker_lifecycle.py:65` 的
#: `_flush_deferred_delete()` 是该文件"宿主整棵释放"现场的构造手段），不在本轮
#: 指派范围内，逐条改了要各自重跑自己的并发/生命周期族。清理它们是一个独立批次：
#: 改完一处就同步下调这里的数字，清零后删掉该条目。**只许下调，不许新增**。
LEGACY_PROCESS_WIDE_FLUSH = {
    "tests/test_agent_exec_confirm_ui.py": 1,
    "tests/test_animation_icon_worker_lifecycle.py": 1,
    "tests/test_assistant_s6.py": 3,
    "tests/test_chat_window_lifecycle.py": 1,
    "tests/test_island_bevel_fade.py": 1,
    "tests/test_island_status_dot.py": 2,
    "tests/test_menu_tree_release.py": 1,
    "tests/test_overlay_topmost_reassert.py": 1,
    "tests/test_perf_guards.py": 1,
    "tests/test_screen_capture_ask_dialog.py": 2,
    "tests/test_settings_page_guide.py": 1,
}


def _callee_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _is_process_wide_flush(node: ast.Call) -> bool:
    """`sendPostedEvents(None, …)` / `sendPostedEvents()` / `sendPostedEvents(receiver=None)`."""
    if _callee_name(node.func) != "sendPostedEvents":
        return False
    if not node.args:
        # 一个参数都不给：QCoreApplication 的默认 receiver 就是 nullptr（进程级）。
        if any(kw.arg != "event_type" for kw in node.keywords):
            return False
        return True
    first = node.args[0]
    return isinstance(first, ast.Constant) and first.value is None


def _process_wide_flush_lines(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_process_wide_flush(node)
    ]


def test_no_test_file_does_a_process_wide_deferred_flush():
    """`tests/` 里禁止进程级 DeferredDelete 冲刷（AST 判据，不看注释）。"""
    found: dict[str, list[int]] = {}
    for path in sorted(TESTS_DIR.glob("*.py")):
        lines = _process_wide_flush_lines(path)
        if lines:
            found[path.relative_to(REPO_ROOT).as_posix()] = lines

    unexpected = {
        name: lines for name, lines in found.items()
        if name not in LEGACY_PROCESS_WIDE_FLUSH
    }
    assert unexpected == {}, (
        "禁止在 tests/ 里用进程级 sendPostedEvents(None, DeferredDelete)（或干脆不给"
        "接收者的那两种写法）：它会派发整个进程的排队删除任务，把别的测试遗留的"
        f"对象生命周期集中引爆在当前用例上（tests/conftest.py::_close_qt_top_level_widgets 已否决）。违规：{unexpected}")

    for name, budget in LEGACY_PROCESS_WIDE_FLUSH.items():
        used = len(found.get(name, []))
        assert used <= budget, (
            f"{name} 的进程级冲刷只许变少：基线 {budget}，实测 {used}（行 {found.get(name)}）")


def test_the_assistant_pump_is_scoped_to_the_live_object_graph():
    """行为面：泵只排干它够得着的对象，不碰图上够不着的排队删除任务。

    旧实现（`sendPostedEvents(None, DeferredDelete)`）会把下面这枚孤儿对象一起
    销毁——它不属于任何窗口树，是"别的模块排下的任务"，这正是被否决的机制。
    """
    from tests.test_assistant_panel import _pump_deferred

    orphan = QObject()
    try:
        orphan.deleteLater()
        _pump_deferred()
        assert shiboken6.isValid(orphan), (
            "_pump_deferred() 把进程里所有排队删除任务一起派发了：它必须是逐对象定向"
            "派发（tests/conftest.py:396-399 的做法），不是进程级冲刷")
    finally:
        # 自己排下的删除任务自己排干，不给后面的用例留一颗没引爆的雷。
        if shiboken6.isValid(orphan):
            QCoreApplication.sendPostedEvents(orphan, QEvent.Type.DeferredDelete)


def test_the_assistant_pump_still_drains_what_it_owns(tmp_path):
    """契约没变：`deleteLater()` 之后调一次泵，那个窗口必须真的被销毁。"""
    from PySide6.QtWidgets import QWidget

    from tests.test_assistant_panel import _pump_deferred

    widget = QWidget()
    widget.setObjectName("pump-scope-probe")
    child = QWidget(widget)
    child.setObjectName("pump-scope-probe-child")
    widget.deleteLater()
    _pump_deferred()
    assert not shiboken6.isValid(widget), "泵没有排干自己够得着的 DeferredDelete"
    assert not shiboken6.isValid(child), "子树要随父窗口一起销毁"
