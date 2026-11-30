# -*- coding: utf-8 -*-
"""`legacy_event_mapping` 拆分（第一批）的兼容性守卫。

`pet/agent_link/__init__.py` 里那块「旧事件 → 统一状态词汇」的映射搬进了
`pet/agent_link/legacy_event_mapping.py`，旧入口按名重导出。这份守卫钉住三件事：

1. **重导出是同一对象**，不是副本——`VALID_STATES` / `DEFAULT_EVENT_STATE_MAP` 是
   可变容器，`dict(...)` / `set(...)` 造出的副本会让任何原地修改分叉成两份；
   旧入口里也不许再长出本地副本（否则重导出被悄悄遮蔽，同样是分叉）。
2. **owning 模块零 Qt、零产品反向依赖**——它只允许 import 标准库 `json`；静态 AST
   与独立加载（绕过包）两路都查。
3. **行为不变**：未知事件仍被忽略、Cursor 工具调用仍进 working、OpenCode
   `tool-calls` 仍不产生假完成。

边界不动：语义层 `event_normalizer` 是另一件事（原始事实 → 语义事件对象），本模块
不许依赖它，也不许把它并进来。
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

import pet.agent_link as agent_link
from pet.agent_link import legacy_event_mapping as legacy

MODULE_PATH = Path(legacy.__file__)
OWNING_MODULE = "pet.agent_link.legacy_event_mapping"

#: 允许出现在 owning 模块里的 import（纯标准库）。加任何一项都要先回答「这一层
#: 为什么需要外部世界」：这一层按设计是纯函数，无 I/O、无 Qt、无产品依赖。
ALLOWED_IMPORT_ROOTS = {"__future__", "json"}

#: 重导出的名字。两张表是可变容器，函数是函数对象。
REEXPORTED_CONTAINERS = ("VALID_STATES", "DEFAULT_EVENT_STATE_MAP")
REEXPORTED_FUNCTIONS = (
    "normalize_event_state",
    "cursor_line_state",
    "cursor_line_tool",
    "opencode_event_state",
    "opencode_event_tool",
)


def _module_level_imports(tree: ast.Module) -> list[str]:
    """收集文件里所有 import 语句的「根模块」，相对 import 逐字记下前导点。"""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.append("." * node.level + (node.module or ""))
    return found


def _top_level_bindings(tree: ast.Module) -> set[str]:
    """模块顶层自己定义/赋值出来的名字（不算 import）。"""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


# —— 1. 旧入口重导出 = 同一对象 ——

@pytest.mark.parametrize("name", REEXPORTED_CONTAINERS)
def test_mutable_containers_are_reexported_as_the_same_object(name):
    """可变容器必须是同一对象：造副本会让原地修改在两边分叉。"""
    assert getattr(agent_link, name) is getattr(legacy, name), (
        f"pet.agent_link.{name} 与 legacy_event_mapping.{name} 不是同一对象——"
        "重导出时被复制了，原地修改会分叉成两份"
    )
    assert id(getattr(agent_link, name)) == id(getattr(legacy, name))


@pytest.mark.parametrize("name", REEXPORTED_FUNCTIONS)
def test_functions_are_reexported_as_the_same_object(name):
    """函数重导出必须是同一个函数对象（不是包装、不是再定义）。"""
    assert getattr(agent_link, name) is getattr(legacy, name)


def test_old_entry_holds_no_local_copy_that_would_shadow_the_reexport():
    """旧入口不许再长出这些名字的本地定义——那会遮蔽重导出，重新变成两份。"""
    tree = ast.parse(Path(agent_link.__file__).read_text(encoding="utf-8"))
    duplicated = _top_level_bindings(tree) & set(REEXPORTED_CONTAINERS + REEXPORTED_FUNCTIONS)
    assert not duplicated, f"pet/agent_link/__init__.py 又本地定义了 {sorted(duplicated)}"


def test_the_mapping_layer_is_a_real_module_with_its_own_file():
    """搬走的是真模块，不是把整块留在原地换个名字。"""
    assert MODULE_PATH.name == "legacy_event_mapping.py"
    assert MODULE_PATH.parent.name == "agent_link"
    assert len(MODULE_PATH.read_text(encoding="utf-8").splitlines()) < 200


# —— 2. 零 Qt、零产品反向依赖 ——

def test_the_mapping_layer_imports_only_the_standard_library():
    """静态：只许出现标准库 json（以及 `from __future__`），不许相对 import。"""
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    offenders = [
        stmt for stmt in _module_level_imports(tree)
        if stmt.split(".")[0] not in ALLOWED_IMPORT_ROOTS or stmt.startswith(".")
    ]
    assert not offenders, (
        "legacy_event_mapping 出现外部/相对 import：" f"{offenders}；"
        "这一层按设计是纯映射（无 Qt、无 I/O、不依赖 event_normalizer 等语义层模块）"
    )


def test_the_mapping_layer_never_names_the_semantic_layer():
    """职责边界：语义层 `event_normalizer` 的东西不许被并进来或反向依赖。"""
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    referenced = _module_level_imports(tree) + sorted(_top_level_bindings(tree))
    assert not [name for name in referenced if "event_normalizer" in name]


def test_the_mapping_layer_loads_standalone_without_qt_or_the_product():
    """运行期：绕过包直接加载该文件，PySide6 / shiboken6 / pet 一个都不许被拖进来。

    走子进程是因为子模块的普通 import 必然先执行 `pet/agent_link/__init__.py`（那个
    文件本来就带 Qt），进程内断言不成立。
    """
    snippet = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('_legacy_probe', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "roots = {'PySide6', 'shiboken6', 'pet'}\n"
        "leaked = sorted(m for m in sys.modules if m.split('.')[0] in roots)\n"
        "print('LEAKED=' + ','.join(leaked))\n"
        "print('STATES=' + ','.join(sorted(mod.VALID_STATES)))\n"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", snippet, str(MODULE_PATH)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(MODULE_PATH.parent),
    )
    assert done.returncode == 0, f"独立加载失败：{done.stderr}"
    printed = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    assert printed.get("LEAKED") == "", f"独立加载拖进了外部依赖：{printed.get('LEAKED')}"
    assert printed.get("STATES") == "attention,error,idle,sleeping,thinking,working"


# —— 3. 行为不变的三条 ——

def test_unknown_events_are_still_ignored():
    """未知事件不许被默认当成 working（过度触发的老缺陷）。"""
    assert agent_link.normalize_event_state("SomeUnknownThing") == ""
    assert agent_link.normalize_event_state("SomeUnknownThing", "not-a-state") == ""
    assert agent_link.normalize_event_state("", "success") == ""
    assert agent_link.cursor_line_state({"random": True}) == ""
    assert agent_link.cursor_line_tool({"random": True}) == ""
    assert agent_link.opencode_event_state("session.updated.1", "{}") == ""
    assert agent_link.opencode_event_state("message.part.updated.1", "not json") == ""
    assert agent_link.opencode_event_tool("message.part.updated.1", json.dumps({"part": {"type": "text"}})) == ""


def test_cursor_tool_calls_still_land_in_working():
    line = {"role": "assistant", "message": {"content": [{"type": "tool_use", "name": "Shell"}]}}
    assert agent_link.cursor_line_state(line) == "working"
    assert agent_link.cursor_line_tool(line) == "Shell"


def test_opencode_tool_calls_never_report_a_finished_turn():
    """`reason="tool-calls"` = 模型停笔等工具结果，回合未完；翻译成 idle 会出假完成气泡。"""
    waiting = json.dumps({"part": {"type": "step-finish", "reason": "tool-calls"}})
    assert agent_link.opencode_event_state("message.part.updated.1", waiting) == ""
    finished = json.dumps({"part": {"type": "step-finish"}})
    assert agent_link.opencode_event_state("message.part.updated.1", finished) == "idle"
    tool = json.dumps({"part": {"type": "tool", "tool": "bash"}})
    assert agent_link.opencode_event_tool("message.part.updated.1", tool) == "bash"
    assert agent_link.opencode_event_state("message.part.updated.1", tool) == ""
