# -*- coding: utf-8 -*-
"""守卫：往 ``platform_x11_input`` 注入假后端的测试文件，必须自带 autouse 复位。

**为什么要这条**：``_BACKEND`` / ``_PROBE_REASON`` 是 ``pet/platform_x11_input.py`` 的
**模块级**全局量，同进程内跨文件共享。``tests/test_platform_passthrough.py`` 自己把
``sys.platform`` 切成 linux，于是走区域路径；它的整窗开关断言全部建立在「区域不可用」上。
只要有别的文件把假后端留在那里，那 5 条整窗断言就整片落空（``assert overlay.testAttribute(ATTR) is True``）。
两个文件在收集序里挨不到同一片，分片跑通常遇不到，**同一进程按 region → passthrough 的顺序连跑才红**。

漏过的地方是具体的两条：``tests/test_platform_passthrough_region.py`` 里
``test_sprites_drive_the_region`` 与 ``test_non_linux_never_touches_the_region_backend``
不经 ``region_mode`` fixture、自己 ``set_backend_for_tests``，早期没有 teardown。
现在那份文件用 autouse fixture 兜住，**但兜住的是这一天的写法**：以后新增一条
「直接注入」的用例、或者有人把那个 fixture 删了/只留 setup 段，跑单文件仍然全绿，
整文件连跑才红——而且红在**另一个文件**上，定位成本极高。

所以这里用一条**常设结构守卫**替代「CI 再跑一遍全仓连跑」：静态扫 ``tests/test_*.py``，
谁调了 ``set_backend_for_tests``，谁就必须有一个模块级 autouse fixture 在**teardown 段**
（``yield`` 之后）调 ``reset_state()``。纯静态、毫秒级，跟着聚焦分片跑即可，不需要多跑一遍全仓。

守卫自身也不许腐化：``KNOWN_SEAM_FILES`` 是基数（扫不到文件 = 扫描规则坏了，不是"恰好没人用"），
`test_the_guard_flags_*` 是翻面用例（没有 teardown 的写法必须被抓），
`test_reset_state_really_clears_an_injected_backend` 证明 ``reset_state()`` 真的清得掉注入值
——三者缺一，守卫就可能变成一条恒绿的摆设。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from pet import platform_x11_input as xin

TESTS_DIR = Path(__file__).resolve().parent

#: 注入接缝与复位函数名（都在 ``pet/platform_x11_input.py``）。
SEAM = "set_backend_for_tests"
RESET = "reset_state"

#: 基数：本树里确实在调这条接缝的文件。守卫"扫到 0 个文件"也会绿，
#: 所以点名列出来——扫描规则被改坏（改名、挪目录、glob 写错）时立刻红。
KNOWN_SEAM_FILES = frozenset({
    "test_platform_passthrough_region.py",
    "test_platform_x11_backend_reset_guard.py",
    "test_platform_x11_input.py",
})


@pytest.fixture(autouse=True)
def _reset_x11_backend_after_each_case():
    """本文件自己也注入后端（为了证明 ``reset_state`` 清得掉），同样自动复位。"""
    xin.reset_state()
    yield
    xin.reset_state()


def _callee(node: ast.expr) -> str | None:
    """被调者的名字：``xin.set_backend_for_tests(...)`` 与裸名都认。"""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _calls_any(tree: ast.AST, names: set[str]) -> bool:
    return any(
        isinstance(node, ast.Call) and _callee(node.func) in names
        for node in ast.walk(tree)
    )


def _seam_names(tree: ast.AST) -> set[str]:
    """本文件里指向注入接缝的全部名字：原名 + ``from … import set_backend_for_tests as x`` 的别名。

    只认原名会漏掉别名写法（``inject(...)`` 看着与接缝无关，其实同一条全局量）。
    """
    names = {SEAM}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if not (node.module or "").endswith("platform_x11_input"):
            continue
        for alias in node.names:
            if alias.name == SEAM and alias.asname:
                names.add(alias.asname)
    return names


def _is_autouse_fixture(node: ast.AST) -> bool:
    """模块级函数 + ``@pytest.fixture(autouse=True)``。"""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if _callee(target) != "fixture":
            continue
        if not isinstance(dec, ast.Call):
            continue  # 裸 @pytest.fixture 不是 autouse
        for keyword in dec.keywords:
            if keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant):
                if keyword.value.value is True:
                    return True
    return False


def _resets_after_the_yield(fn: ast.AST) -> bool:
    """fixture 的**teardown 段**调了 ``reset_state()``。

    只认 ``yield`` 之后的那次调用：只在 setup 段复位（``reset_state(); yield``）不改
    任何东西——污染发生在用例**之后**，漏 teardown 就是漏掉了唯一有效的那一半。
    """
    yields = [node.lineno for node in ast.walk(fn) if isinstance(node, ast.Yield)]
    if not yields:
        return False
    first_yield = min(yields)
    return any(
        isinstance(node, ast.Call)
        and _callee(node.func) == RESET
        and node.lineno > first_yield
        for node in ast.walk(fn)
    )


def files_missing_a_backend_reset(sources: dict[str, str]) -> list[str]:
    """注入过后端却没有 autouse teardown 复位的文件名（排序）。

    抽成纯函数是为了让守卫能对合成源码做正反例——只对真树断言的话，
    "判据写错"和"树是干净的"这两种情况分不开。
    """
    offenders: list[str] = []
    for name in sorted(sources):
        tree = ast.parse(sources[name])
        if not _calls_any(tree, _seam_names(tree)):
            continue
        if any(
            _is_autouse_fixture(node) and _resets_after_the_yield(node)
            for node in tree.body
        ):
            continue
        offenders.append(name)
    return offenders


def _suite_sources() -> dict[str, str]:
    """``tests/test_*.py`` 里提到接缝的文件源码（纯文本预筛，AST 只解析这几个）。"""
    sources: dict[str, str] = {}
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if SEAM in text:
            sources[path.name] = text
    return sources


# ------------------------------------------------------------------ 真树
def test_every_file_that_injects_the_x11_backend_resets_it_after_each_case():
    """真树判据：注入 x11 假后端的文件，一个都不许漏 teardown 复位。"""
    offenders = files_missing_a_backend_reset(_suite_sources())
    assert offenders == [], (
        "这些文件往 platform_x11_input 注入了假后端却没有 autouse teardown 复位，"
        "会把「区域路径可用」留给同进程后面跑的文件（test_platform_passthrough.py 的整窗开关断言会落空）："
        f"{offenders}"
    )


def test_the_guard_sees_the_known_injection_sites():
    """基数锁定：扫描必须真的命中这些文件，"一个都没扫到"不算绿。"""
    seen = set(_suite_sources())
    assert KNOWN_SEAM_FILES <= seen, f"守卫没扫到这些用接缝的文件：{sorted(KNOWN_SEAM_FILES - seen)}"


# ------------------------------------------------------------------ 翻面
def test_the_guard_flags_an_injection_without_any_fixture():
    """没有 fixture 的注入（就是当初那两条用例的写法）必须被抓。"""
    source = (
        "from pet import platform_x11_input as xin\n"
        "\n"
        "def test_injects_and_never_resets():\n"
        "    xin.set_backend_for_tests(object())\n"
    )
    assert files_missing_a_backend_reset({"test_leaky.py": source}) == ["test_leaky.py"]


def test_the_guard_flags_an_aliased_injection():
    """别名导入（``from … import set_backend_for_tests as inject``）也是同一条全局量。"""
    source = (
        "from pet.platform_x11_input import set_backend_for_tests as inject\n"
        "\n"
        "def test_injects_and_never_resets():\n"
        "    inject(object())\n"
    )
    assert files_missing_a_backend_reset({"test_aliased.py": source}) == ["test_aliased.py"]


def test_the_guard_flags_a_setup_only_reset():
    """``reset_state(); yield``：只复位了开头，用例留下的后端照样泄给下一个文件。"""
    source = (
        "import pytest\n"
        "from pet import platform_x11_input as xin\n"
        "\n"
        "@pytest.fixture(autouse=True)\n"
        "def _reset():\n"
        "    xin.reset_state()\n"
        "    yield\n"
        "\n"
        "def test_injects():\n"
        "    xin.set_backend_for_tests(object())\n"
    )
    assert files_missing_a_backend_reset({"test_setup_only.py": source}) == ["test_setup_only.py"]


def test_the_guard_accepts_both_teardown_shapes_in_use():
    """两种现役写法都要算数：``yield`` 之后复位、``try/finally`` 里复位。"""
    after_yield = (
        "import pytest\n"
        "from pet import platform_x11_input as xin\n"
        "\n"
        "@pytest.fixture(autouse=True)\n"
        "def _reset():\n"
        "    yield\n"
        "    xin.reset_state()\n"
        "\n"
        "def test_injects():\n"
        "    xin.set_backend_for_tests(object())\n"
    )
    try_finally = (
        "import pytest\n"
        "from pet import platform_x11_input as xin\n"
        "\n"
        "@pytest.fixture(autouse=True)\n"
        "def _reset():\n"
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        "        xin.reset_state()\n"
        "\n"
        "def test_injects():\n"
        "    xin.set_backend_for_tests(object())\n"
    )
    assert files_missing_a_backend_reset({
        "test_after_yield.py": after_yield,
        "test_try_finally.py": try_finally,
    }) == []


# ------------------------------------------------------------------ 接缝本体
def test_reset_state_really_clears_an_injected_backend():
    """``reset_state()`` 真的清得掉注入值——否则上面那条"有 teardown"就是空话。"""
    xin.reset_state()
    try:
        xin.set_backend_for_tests(object())
        assert xin._backend_cache() is not None, "注入没生效：守卫盯的接缝已经不是同一个"
    finally:
        xin.reset_state()
    assert xin._backend_cache() is None, "reset_state 没清掉注入值：autouse teardown 挡不住跨文件污染"
