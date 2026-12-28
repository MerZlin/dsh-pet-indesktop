# -*- coding: utf-8 -*-
"""产品流程清单：哪些用例的源码可见面板或真 stdio 接线。

**做法是自动扫描 + 基线 + 守卫**，不是人工列举：

* **扫描**：逐个 `tests/test_*.py` 解析 AST，从顶层 `test_*` 函数与测试类里的
  `test_*` 方法正文找面板/stdio 接线调用、以及真子进程入口；仅设置、读取或透传
  `PET_HARNESS_BIN` 不算证据。同文件帮手（模块级、`self.<method>`、`Class.<method>`）
  最多跟两跳；参数显式请求的同文件 `@pytest.fixture` 看夹具正文，并只在夹具正文真的
  调用过依赖时沿依赖再走一层（`return engine` 这种纯透传不算）。文件名、注释、字符串
  文本和同文件其他用例的独立命中都不算证据。跳过常量 `if`/`while` 的死分支及显式退出
  后的同块语句；不做通用可达性分析。
* **真子进程**：`[sys.executable, "-m", "pet"|"tests.…"]` 这种模块入口，或命令里静态
  点名 `packaging` / `*.py` 的脚本入口，算真实进程证据；`python -c "…"` 的内联脚本与
  动态 `str(…)` 帮手脚本不算（脚本文本不是用例正文，动态名字与临时助手脚本分不开）。
* **基线**：扫描结果存进 `product_e2e_baseline.json`，逐文件、逐用例。
* **守卫**：`test_product_e2e_manifest.py` 比对"当前扫描"与"基线"，任何差异都红，并指出
  是哪个文件的哪个用例。想让差异合法，就得显式重算基线并 review 那份 diff——这一步就是
  上游的"数量守卫"，只是粒度到了用例名。

**边界**：不解析 `getattr` 动态调用、跨文件帮手，也不解析写在字符串里交给子进程执行的
脚本（例如 `_run_child()` 收到的脚本文本中构造面板，仍记不到）。因此清单只列出有直接
调用或有界本地调用证据的用例，不是运行时覆盖证明；命中不代表用例本次实际运行或接到了
真实进程。

更新基线（改动后必须 review diff 再提交）::

    python -B -m tests.product_e2e_manifest --update

`--update` 与守卫共用 `problems()`：先写基线，再按守卫的同一套判据自检（规模句、下限、
逐用例是否仍扫得到、钉住的用例），自检不过就非零退出。所以"工具说已更新"等于"守卫会绿"，
不会出现工具写了一份守卫当场拒收的基线。
"""

from __future__ import annotations

import ast
import json
import re
import sys
import warnings
from collections.abc import Iterator
from datetime import date
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
BASELINE_PATH = TESTS_DIR / "product_e2e_baseline.json"
#: 守卫文件里写着"现行规模"那句话；规模数字由 `--update` 改写，检查也从这里读。
GUARD_PATH = TESTS_DIR / "test_product_e2e_manifest.py"

#: 有效基线的下限：低于它就是扫描口径坏了，而不是"恰好没有 e2e"。保留 40 / 600 作为大批
#: 漏扫的粗略下限，不随解析口径放宽而抬高，也不是覆盖率目标；退回直证也可能过下限，须由
#: 基线逐条比对和帮手、夹具正反例抓住。不同扫描口径之间的差额不代表运行时覆盖的增减。
#: `--update` 用同一对常数自检，扫坏了会拒绝写基线。
MINIMUM_FILES = 40
MINIMUM_CASES = 525  # 2026-12-28：旧面板死 lane 栈测试退役使规模由 600 附近降至 554，下限随有意删减下调防漏扫。

#: 钉住的用例：取证一度被收进签名默认值而从清单里静默消失。扫描只看用例正文与显式请求的
#: 同文件夹具（绑定不是调用），所以钉在这里；`--update` 掉不动它们，掉出去就拒绝写基线。
PINNED_CASES = {
    "test_harness_projection.py": frozenset({
        "test_every_registered_harness_reason_code_has_a_product_mapping",
    }),
}

#: 守卫里那句规模：`N 个文件 / M 个用例（YYYY-MM-DD）`。
_SCALE_SENTENCE = re.compile(r"\d+ 个文件 / \d+ 个用例（\d{4}-\d{2}-\d{2}）")

#: Panel 后缀和设置窗口是 Qt 构造入口；三个帮手也构造真面板，不是替身。
PANEL_SUFFIX = "Panel"
PANEL_CALLS = frozenset({"AiSettingsWindow", "_panel", "_make_panel", "open_todo_panel"})
#: 客户端与测试帮手：定位/隔离真实二进制，或接入、观察真实 stdio 子进程。
STDIO_CALLS = frozenset({"HarnessClient", "serve_process", "child_env", "harness_binary"})
STDIO_DOTTED_CALLS = frozenset({"harness_client.Client", "HarnessClient.open_stdio"})
#: 真子进程的入口调用。只认 Python 入口，不把 `git` / `node` / `cmd` 当产品证据。
SUBPROCESS_CALLS = frozenset({
    "subprocess.run", "subprocess.Popen", "subprocess.check_call",
    "subprocess.check_output", "subprocess.call",
})
#: `-m` 后面只认产品与这套测试自己的模块；`-m pip` / `-m pytest` 不是产品进程。
PYTHON_ENTRY_PREFIXES = ("pet.", "tests.")

_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _dotted_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        if parent:
            return f"{parent}.{node.attr}"
    return ""


def _reachable_body(body: list[ast.stmt]) -> Iterator[ast.AST]:
    for statement in body:
        yield from _reachable_nodes(statement)
        if isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            break


def _reachable_nodes(node: ast.AST) -> Iterator[ast.AST]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return
    if isinstance(node, (ast.If, ast.While)) and isinstance(node.test, ast.Constant):
        yield from _reachable_body(node.body if node.test.value else node.orelse)
        return
    yield node
    for _, value in ast.iter_fields(node):
        if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
            yield from _reachable_body(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, ast.AST):
                    yield from _reachable_nodes(item)
        elif isinstance(value, ast.AST):
            yield from _reachable_nodes(value)


def _command_elements(call: ast.Call) -> list[ast.expr]:
    """子进程命令的静态元素；命令不是字面量列表时只当成一个表达式。"""
    if not call.args:
        return []
    command = call.args[0]
    return list(command.elts) if isinstance(command, ast.List) else [command]


def _python_child_entry(call: ast.Call) -> bool:
    """这条命令是不是真的起了一个 Python 产品/测试入口。

    * `[sys.executable, "-m", "pet…"|"tests.…"]`：模块入口；
    * `[sys.executable, <静态点名 packaging 或 *.py 的路径>]`：打包/测试脚本入口。

    `python -c "…"` 的内联脚本文本不解析（与文档字符串同一边界），动态 `str(…)`
    脚本名也不认——同一个形状被大量临时助手脚本使用，认了就是拿"起过一个进程"冒充
    "跑过产品"。
    """
    elements = _command_elements(call)
    if len(elements) < 2 or _dotted_name(elements[0]) != "sys.executable":
        return False
    for index, element in enumerate(elements[1:], start=1):
        if isinstance(element, ast.Constant) and element.value == "-m":
            following = elements[index + 1] if index + 1 < len(elements) else None
            if isinstance(following, ast.Name):
                # 模块名放在同文件常量里（`HELPER = "tests.helpers.…"`）仍是真模块入口；
                # 它没有内联脚本的能力，也不会把临时助手脚本的名字混进来。
                return True
            if (isinstance(following, ast.Constant) and isinstance(following.value, str)
                    and (following.value == "pet"
                         or following.value.startswith(PYTHON_ENTRY_PREFIXES))):
                return True
    constants = [node.value for node in _reachable_nodes(elements[1])
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    return any(text.endswith(".py") or text == "packaging" or text.startswith("packaging/")
               for text in constants)


def _is_evidence(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = _dotted_name(node.func)
    last = name.rsplit(".", 1)[-1]
    if (last.endswith(PANEL_SUFFIX) or last in PANEL_CALLS or last in STDIO_CALLS
            or name in STDIO_DOTTED_CALLS):
        return True
    return name in SUBPROCESS_CALLS and _python_child_entry(node)


def _is_fixture(func: _Function) -> bool:
    return any(
        _dotted_name(decorator.func if isinstance(decorator, ast.Call) else decorator)
        == "pytest.fixture"
        for decorator in func.decorator_list
    )


def _call_helper(
    node: ast.Call, functions: dict[str, _Function],
    classes: dict[str, dict[str, _Function]], class_methods: dict[str, _Function] | None,
) -> tuple[_Function | None, bool]:
    """这次调用指向的同文件帮手：`(帮手, 是不是类方法)`。"""
    if isinstance(node.func, ast.Name):
        return functions.get(node.func.id), False
    if not (isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)):
        return None, False
    owner, attribute = node.func.value.id, node.func.attr
    if owner == "self":
        return (class_methods.get(attribute) if class_methods else None), True
    return classes.get(owner, {}).get(attribute), True


def _body_has_evidence(
    func: _Function, functions: dict[str, _Function], *,
    remaining: int, classes: dict[str, dict[str, _Function]],
    fixtures: dict[str, _Function],
    class_methods: dict[str, _Function] | None = None,
    path: frozenset[_Function] = frozenset(),
) -> bool:
    # 同文件帮手最多跟两跳（模块级 / 类方法各走自己的解析）；路径内不重复。
    if func in path:
        return False
    path = path | {func}
    for node in _reachable_body(func.body):
        if _is_evidence(node):
            return True
        if remaining and isinstance(node, ast.Call):
            helper, is_method = _call_helper(node, functions, classes, class_methods)
            if helper is not None and _body_has_evidence(
                helper, functions, remaining=remaining - 1, classes=classes,
                fixtures=fixtures,
                # 模块级帮手没有 `self`；类方法只在同一个类里继续解析。
                class_methods=class_methods if is_method else None,
                path=path,
            ):
                return True
    return False


def _fixture_calls_dependency(fixture: _Function, name: str) -> bool:
    """夹具正文是否**真的调用**了这个依赖（`dep()` / `dep.method()`）。

    只是 `return dep` 的纯透传不算：那等于"用例自己拿到这个夹具"，不是夹具替用例
    搭了另一层接线——与"只透传环境变量不算证据"是同一条口径。
    """
    for node in _reachable_body(fixture.body):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if isinstance(target, ast.Name) and target.id == name:
            return True
        if isinstance(target, ast.Attribute):
            root: ast.expr = target.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id == name:
                return True
    return False


def _fixture_has_evidence(
    fixture: _Function, functions: dict[str, _Function], *,
    classes: dict[str, dict[str, _Function]], fixtures: dict[str, _Function],
    class_methods: dict[str, _Function] | None = None, allow_helpers: bool = False,
    depth: int = 1, path: frozenset[_Function] = frozenset(),
) -> bool:
    """显式请求的夹具：正文一层 + **真的被调用过的**依赖，最多再走一层。

    `allow_helpers` 只给**类夹具**：它正文里的 `self._open()` 是同一个类的另一个
    方法，和"模块夹具去调一个模块级帮手"不是一件事（后者仍由守卫的反例钉死）。
    """
    if fixture in path:
        return False
    path = path | {fixture}
    # 这里查的是夹具**自己的正文**，所以不能把夹具本身放进调用路径的起点。
    if _body_has_evidence(fixture, functions, remaining=1 if allow_helpers else 0,
                          classes=classes, fixtures=fixtures,
                          class_methods=class_methods):
        return True
    if not depth:
        return False
    for argument in (*fixture.args.posonlyargs, *fixture.args.args, *fixture.args.kwonlyargs):
        nested = fixtures.get(argument.arg)
        if (nested is not None and nested is not fixture
                and _fixture_calls_dependency(fixture, argument.arg)
                and _fixture_has_evidence(nested, functions, classes=classes,
                                          fixtures=fixtures, class_methods=class_methods,
                                          allow_helpers=allow_helpers,
                                          depth=depth - 1, path=path)):
            return True
    return False


def _case_has_evidence(
    func: _Function, functions: dict[str, _Function], fixtures: dict[str, _Function], *,
    classes: dict[str, dict[str, _Function]],
    class_methods: dict[str, _Function] | None = None,
) -> bool:
    if _body_has_evidence(func, functions, remaining=2, classes=classes,
                          fixtures=fixtures, class_methods=class_methods):
        return True
    # 夹具仅按用例的显式参数名取同文件正文；autouse 与未请求的夹具都不算。
    for argument in (*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs):
        fixture = fixtures.get(argument.arg)
        if fixture is None:
            continue
        # 类夹具允许沿 `self.<method>` 再看一跳；模块夹具的帮手调用仍不算。
        is_class_fixture = bool(class_methods and argument.arg in class_methods)
        if _fixture_has_evidence(fixture, functions, classes=classes,
                                 fixtures=fixtures, class_methods=class_methods,
                                 allow_helpers=is_class_fixture):
            return True
    return False


def _class_methods(tree: ast.Module) -> dict[str, dict[str, _Function]]:
    return {
        node.name: {
            child.name: child for child in node.body
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for node in tree.body if isinstance(node, ast.ClassDef)
    }


def _e2e_cases(source: str) -> list[str]:
    try:
        with warnings.catch_warnings():
            # 扫描的是别人的源码：一处旧的非法转义不该把清单输出刷成警告墙。
            # 这里只读 AST，判据与结果都不变。
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError:  # pragma: no cover - 语法坏掉由别的测试抓
        return []
    functions = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    fixtures = {name: func for name, func in functions.items() if _is_fixture(func)}
    classes = _class_methods(tree)
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_") and _case_has_evidence(
                    node, functions, fixtures, classes=classes):
                names.append(node.name)
        elif isinstance(node, ast.ClassDef):
            methods = classes[node.name]
            merged = {**fixtures, **{name: func for name, func in methods.items()
                                     if _is_fixture(func)}}
            for child in node.body:
                if (isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and child.name.startswith("test_")
                        and _case_has_evidence(child, functions, merged,
                                               classes=classes, class_methods=methods)):
                    names.append(child.name)
    # 同名函数/方法在同一文件里只记一次；基线是一份用例名清单。
    return list(dict.fromkeys(names))


def is_real_e2e(source: str) -> bool:
    """源码是否至少含一个命中静态真环境证据的顶层用例。"""
    return bool(_e2e_cases(source))


def scan() -> dict[str, list[str]]:
    """`{文件名: [用例名...]}`，只含至少一条命中静态证据的文件。"""
    found: dict[str, list[str]] = {}
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover
            continue
        names = _e2e_cases(source)
        if names:
            found[path.name] = names
    return found


def load_baseline() -> dict[str, list[str]]:
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def write_baseline(manifest: dict[str, list[str]]) -> None:
    BASELINE_PATH.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def differences(
    current: dict[str, list[str]], baseline: dict[str, list[str]]
) -> list[str]:
    """人类可读的差异行；空列表表示一致。"""
    out: list[str] = []
    for name in sorted(set(current) - set(baseline)):
        out.append(f"+ 新文件（未登记）：{name}（{len(current[name])} 个用例）")
    for name in sorted(set(baseline) - set(current)):
        out.append(f"- 文件不再有真环境用例：{name}")
    for name in sorted(set(current) & set(baseline)):
        added = [item for item in current[name] if item not in baseline[name]]
        removed = [item for item in baseline[name] if item not in current[name]]
        for item in added:
            out.append(f"+ {name}::{item}")
        for item in removed:
            out.append(f"- {name}::{item}")
    return out


def scale_sentence(manifest: dict[str, list[str]]) -> str:
    """守卫里那句"现行规模"的数字部分；写和读共用这一个格式。"""
    return f"{len(manifest)} 个文件 / {sum(len(names) for names in manifest.values())} 个用例"


def write_scale_sentence(manifest: dict[str, list[str]]) -> None:
    """把守卫里那句规模改成与基线一致；规模没变就原样留着，免得白改日期。

    找不到那唯一一处就报错而不是悄悄跳过——跳过正是"工具说已更新、注释仍在说谎"的来源。
    """
    text = GUARD_PATH.read_text(encoding="utf-8")
    found = _SCALE_SENTENCE.findall(text)
    if len(found) != 1:
        raise SystemExit(
            f"{GUARD_PATH.name} 里应有且只有一处「N 个文件 / M 个用例（YYYY-MM-DD）」，"
            f"实为 {len(found)} 处"
        )
    sentence = scale_sentence(manifest)
    if found[0].startswith(f"{sentence}（"):
        return
    GUARD_PATH.write_text(
        text.replace(found[0], f"{sentence}（{date.today().isoformat()}）"), encoding="utf-8")


def problems(current: dict[str, list[str]]) -> list[str]:
    """守卫的全部静态判据，一次算完；空列表表示守卫会绿。

    `--update` 写盘之后调同一个函数，所以工具和检查不存在两套标准。
    """
    if not BASELINE_PATH.is_file():
        return [f"基线文件缺失：{BASELINE_PATH.name}"]
    baseline = load_baseline()
    out = differences(current, baseline)
    files = len(baseline)
    cases = sum(len(names) for names in baseline.values())
    if files < MINIMUM_FILES:
        out.append(f"基线只有 {files} 个文件，低于下限 {MINIMUM_FILES}")
    if cases < MINIMUM_CASES:
        out.append(f"基线只有 {cases} 个用例，低于下限 {MINIMUM_CASES}")
    if scale_sentence(baseline) not in GUARD_PATH.read_text(encoding="utf-8"):
        out.append(f"守卫里的现行规模不是「{scale_sentence(baseline)}」")
    for name, names in baseline.items():
        if name not in current:
            out.append(f"基线里的 {name} 已扫不到")
            continue
        for case in names:
            if not case.startswith("test_"):
                out.append(f"{name}::{case} 不像一个用例名")
            elif case not in current[name]:
                out.append(f"基线里的 {name}::{case} 在文件里找不到")
    for name, pinned in PINNED_CASES.items():
        tracked = set(current.get(name, ()))
        for case in sorted(pinned - tracked):
            out.append(f"钉住的 {name}::{case} 不在取证清单里")
    return out


def _report_change(previous: dict[str, list[str]], current: dict[str, list[str]]) -> None:
    """`--update` 把"这次改了什么"打出来，避免拿一句"已更新"盖住整片删改。"""
    added = sorted(set(current) - set(previous))
    gone = sorted(set(previous) - set(current))
    print(f"相对旧基线：+{len(added)} 个文件 / -{len(gone)} 个文件")
    for name in added:
        print(f"+ 文件 {name}（{len(current[name])} 个用例）")
    for name in gone:
        print(f"- 文件 {name}（原 {len(previous[name])} 个用例）")
    for name in sorted(set(current) & set(previous)):
        plus = [case for case in current[name] if case not in previous[name]]
        minus = [case for case in previous[name] if case not in current[name]]
        if plus or minus:
            print(f"~ {name}（+{len(plus)} / -{len(minus)} 个用例）")


def main(argv: list[str]) -> int:
    current = scan()
    if "--update" in argv:
        previous = load_baseline() if BASELINE_PATH.is_file() else {}
        write_baseline(current)
        write_scale_sentence(current)
        remaining = problems(current)
        if remaining:
            print("自检未过，守卫仍会红：")
            print("\n".join(remaining))
            return 1
        _report_change(previous, current)
        print(f"基线已更新并自检通过：{scale_sentence(current)}")
        return 0
    remaining = problems(current)
    if remaining:
        print("与基线不一致：")
        print("\n".join(remaining))
        return 1
    print(f"一致：{scale_sentence(current)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
