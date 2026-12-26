# -*- coding: utf-8 -*-
"""真 e2e 清单：把「真起进程 / 真走调度 / 不 mock 生命周期」写成可复算扫描。

与 `product_e2e_manifest.py` 的分工：那份是「构造过真面板或接过 stdio 接线」的宽口径
产品流程清单（300 个文件 / 2071 个用例）；本文件是「真 e2e」的窄口径。一个用例同时满足
下面三条才入表：

1. **真起进程**：用例可达调用链里存在启动/接入真实产品进程的证据——`HarnessClient.open_stdio`、
   `HarnessSupervisor(...).acquire(...)`、起 `pet-harness` / Python 产品入口的 `subprocess.*`、
   显式 `HarnessAssistant(engine="stdio"|"pipe")` 的真回合，或真实 `AssistantPanel` 在显式
   stdio/pipe 引擎（或 `delenv(ENGINE_ENV)` 后默认引擎）下经真实 `HarnessLane` 发消息。
   只 `harness_binary()` / `serve_process()` 观测、只构造面板、`HarnessClient(假 transport)`、
   `ENGINE_OFF`、conftest 的 `setenv(ENGINE_ENV, "off")` 都不算。
2. **真走调度**：用例把动作送进真实回合/调度入口并读取真实结果——`submit` / `send_message` /
   `submit_turn` 至少其一，且有 `wait_for_terminal` / `next_event` / `projection` / `subscribe` /
   `_pump` / `wait_for_qt` / `waitUntil` / `wait` / `processEvents` / `turn_terminal` 等观察；
   或经真实 `HarnessClient` 的 `schedule.*` / `scheduleHost` /\u0067oal.* RPC 走调度主机并观察结果。
   仅握手、attach/detach、纯 `call("ping")` / memory / config / history 读写不算。
3. **不 mock 生命周期**：不替换进程、连接、回合、调度器的生命周期入口：不 monkeypatch
   `open_stdio` / `acquire` / `start` / `stop` / `close` / `shutdown` / `cancel` / `submit`
   / `_dispatch` / `_request` / `attach` / `detach` / 传输 write 等生命周期方法，也不把
   `_FakeAssistant` / `_FakeTurn` / `Stub*` 之类注入 `lane._assistant` / `lane.turn` /
   `client` / `transport`。允许的观测性包装（先保存原方法、包装体仍调用原方法）不算 mock；
   脚本 provider（`write_script`）、隔离目录/环境（`isolated`/`child_env`）、注入时钟
   （`MutableClock`）、呈现/确认/动作边缘替身（`FakeDelivery`/`FakeConfirmer`/
   `StubCoordinator`）与聊天服务替身 `_FakeService`（Harness 通道仍真）不算 mock 生命周期。

**边界**：纯静态 AST，沿同文件与导入的 `tests.*` 帮手/显式请求的夹具最多 12 跳、属性调用
在「基对象类型未知」时按同文件唯一方法名兜底解析；不解析 `getattr` 动态分派、跨进程脚本文本
内容与运行时实际分支。命中是「源码可证明具备三类证据」，不是运行时覆盖率证明。

更新基线（改动后 review diff 再提交）::

    python -B -m tests.real_e2e_manifest --update
"""

from __future__ import annotations

import ast
import json
import re
import sys
import warnings
from collections import deque
from collections.abc import Iterator
from datetime import date
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
BASELINE_PATH = TESTS_DIR / "real_e2e_baseline.json"
GUARD_PATH = TESTS_DIR / "test_real_e2e_manifest.py"

MINIMUM_FILES = 30
MINIMUM_CASES = 100

#: 扫描器自身与宽口径清单守卫：前者是判据正文，后者用字符串样例自检，都不是产品 e2e。
EXCLUDED_FILES = frozenset({"test_real_e2e_manifest.py", "test_product_e2e_manifest.py"})

_SCALE_SENTENCE = re.compile(r"\d+ 个文件 / \d+ 个用例（\d{4}-\d{2}-\d{2}）")

#: 生命周期方法名片段：patch 到这些名字（且不是保留原调用的观测包装）算 mock 生命周期。
_LIFECYCLE_FRAGMENTS = (
    "open_stdio", "serve_process", "start", "stop", "close", "shutdown", "terminate",
    "kill", "join", "spawn", "acquire", "release", "restart", "reconnect", "cancel",
    "submit", "attach", "detach", "dispatch", "request", "publish", "schedule",
    "wait_for_terminal", "next_event", "processEvents", "Popen", "connect",
    "disconnect", "retire", "_claim", "_bind",
)
_GENERIC_IO = frozenset({"write", "read", "send", "recv", "poll", "open", "flush"})
_IO_TARGET_TOKENS = (
    "client", "transport", "stdio", "pipe", "stream", "socket", "stdout", "stdin",
    "subprocess", "process", "harness_client",
)
_SYMBOL_TARGETS = frozenset({
    "HarnessAssistant", "HarnessLane", "HarnessClient", "HarnessTurn",
    "HarnessSupervisor", "SchedulerService", "AssistantPanel",
})
_FAKE_NAME_HINTS = (
    "FakeAssistant", "FakeTurn", "FakeClient", "FakeHarness", "FakeLane",
    "StubAssistant", "StubClient", "StubHarness", "StubScheduler",
    "MockClient", "MockAssistant",
)


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    return ""


def _last(dotted: str) -> str:
    return dotted.rsplit(".", 1)[-1] if dotted else ""


def _parse(path: Path) -> ast.Module | None:
    try:
        source = path.read_text(encoding="utf-8")
    except OSError:  # pragma: no cover
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse(source)
    except SyntaxError:  # pragma: no cover
        return None


class _Function:
    __slots__ = ("module", "cls", "node", "name", "key")

    def __init__(self, module: str, cls: str | None, node: ast.FunctionDef | ast.AsyncFunctionDef):
        self.module = module
        self.cls = cls
        self.node = node
        self.name = node.name
        self.key = (module, cls, node.name)


class _Module:
    def __init__(self, name: str, tree: ast.Module):
        self.name = name
        self.tree = tree
        self.funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.class_methods: dict[str, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {}
        self.imports: dict[str, tuple[str, ...]] = {}
        self._index()

    def _index(self) -> None:
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.funcs[node.name] = node
            elif isinstance(node, ast.ClassDef):
                methods = {
                    child.name: child for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
                self.classes[node.name] = node
                self.class_methods[node.name] = methods
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    self.imports[local] = ("module", alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    local = alias.asname or alias.name
                    self.imports[local] = ("symbol", node.module, alias.name)


def _is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        _dotted(decorator.func if isinstance(decorator, ast.Call) else decorator) == "pytest.fixture"
        for decorator in node.decorator_list
    )


def _is_autouse(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call) or _dotted(decorator.func) != "pytest.fixture":
            continue
        for keyword in decorator.keywords:
            if (keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value):
                return True
    return False


def _walk_nodes(node: ast.AST, *, skip_defs: bool = True) -> Iterator[ast.AST]:
    stack = [node]
    while stack:
        current = stack.pop()
        if skip_defs and isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef,
                                               ast.ClassDef, ast.Lambda)):
            continue
        yield current
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


def _collect_nested_calls(node: ast.AST) -> set[str]:
    names: set[str] = set()
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Call):
            dotted = _dotted(current.func)
            if dotted:
                names.add(dotted)
                names.add(_last(dotted))
        stack.extend(ast.iter_child_nodes(current))
    return names


class _Index:
    """一次扫描期内的模块/符号/直接证据缓存。"""

    def __init__(self, tests_dir: Path):
        self.tests_dir = tests_dir
        self.modules: dict[str, _Module] = {}
        for path in sorted(tests_dir.glob("*.py")):
            tree = _parse(path)
            if tree is not None:
                self.modules[path.stem] = _Module(path.stem, tree)
        # 同文件唯一方法名兜底表：(module, method) -> [(module, cls, name)] 或 None(歧义)
        self._methods: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        for name, module in self.modules.items():
            for cls_name, methods in module.class_methods.items():
                for method in methods:
                    self._methods.setdefault((name, method), []).append((name, cls_name, method))
        self._direct_cache: dict[tuple[str, str | None, str], dict] = {}
        self._callees_cache: dict[tuple[str, str | None, str], list[_Function]] = {}

    # ------------------------------------------------------------ 符号解析
    def _resolve_symbol(self, module_name: str, symbol: str, depth: int = 0):
        if depth > 6:
            return None
        module = self.modules.get(module_name)
        if module is None and module_name.startswith("tests."):
            module = self.modules.get(module_name.split(".", 1)[1])
        if module is None:
            return None
        if symbol in module.funcs:
            return ("func", module.name, None, symbol)
        if symbol in module.classes:
            return ("class", module.name, None, symbol)
        if symbol in module.imports:
            kind = module.imports[symbol]
            if kind[0] == "module":
                return ("module", kind[1], None, None)
            return self._resolve_import(kind[1], kind[2], depth + 1)
        return None

    def _resolve_import(self, target_mod: str, target_sym: str, depth: int = 0):
        if depth > 6:
            return None
        if target_mod == "tests":
            return ("module", target_sym, None, None)
        base = target_mod.split(".")[-1] if target_mod.startswith("tests.") else target_mod
        target = self.modules.get(base)
        if target is None:
            return None
        if target_sym in target.funcs:
            return ("func", base, None, target_sym)
        if target_sym in target.classes:
            return ("class", base, None, target_sym)
        if target_sym in target.imports:
            kind = target.imports[target_sym]
            if kind[0] == "module":
                return ("module", kind[1], None, None)
            return self._resolve_import(kind[1], kind[2], depth + 1)
        return None

    def _local_alias(self, module: _Module, name: str):
        if name in module.funcs:
            return ("func", module.name, None, name)
        if name in module.classes:
            return ("class", module.name, None, name)
        if name in module.imports:
            kind = module.imports[name]
            if kind[0] == "module":
                return ("module", kind[1], None, None)
            return self._resolve_import(kind[1], kind[2])
        return None

    def _function_for(self, module_name: str, cls: str | None, name: str):
        if module_name.startswith("tests."):
            module_name = module_name.split(".", 1)[1]
        module = self.modules.get(module_name)
        if module is None:
            return None
        if cls is not None:
            node = module.class_methods.get(cls, {}).get(name)
        else:
            node = module.funcs.get(name)
        return _Function(module.name, cls, node) if node is not None else None

    # ------------------------------------------------------------ 直接证据
    def _analyze(self, func: _Function) -> dict:
        cached = self._direct_cache.get(func.key)
        if cached is not None:
            return cached
        module = self.modules.get(func.module)
        facts = {
            "calls": [], "attrs": set(), "strings": set(),
            "attr_assignments": [], "name_assignments": [], "mock_reasons": set(),
        }
        if module is None:
            self._direct_cache[func.key] = facts
            return facts
        callees: list[_Function] = []
        call_targets: list[tuple[str, ast.Call]] = []
        saved_originals: dict[str, str] = {}
        nested_calls: dict[str, set[str]] = {}
        var_types: dict[str, tuple[str, str]] = {}

        node = func.node
        # 默认参数里的常量/属性/字符串也要算（例如 `engine=ENGINE_STDIO`）。
        for default in [*node.args.defaults, *node.args.kw_defaults]:
            if default is not None:
                for item in _walk_nodes(default, skip_defs=False):
                    if isinstance(item, ast.Constant) and isinstance(item.value, str):
                        facts["strings"].add(item.value)
                    elif isinstance(item, ast.Attribute):
                        facts["attrs"].add(item.attr)

        # 嵌套函数体（wrapper / 回调）里的调用，用于观测包装判定。
        nested_defs: dict[str, ast.AST] = {}
        for child in ast.walk(node):
            if child is node:
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                nested_defs[child.name] = child
            elif isinstance(child, ast.Lambda):
                nested_defs[f"<lambda@{child.lineno}>"] = child
        for name, child in nested_defs.items():
            calls = _collect_nested_calls(child)
            nested_calls[name] = calls

        body_stack = list(node.body)
        while body_stack:
            item = body_stack.pop()
            if isinstance(item, ast.ClassDef):
                continue
            body_stack.extend(ast.iter_child_nodes(item))
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                facts["strings"].add(item.value)
            if isinstance(item, ast.Attribute):
                facts["attrs"].add(item.attr)
            if isinstance(item, (ast.Assign, ast.AnnAssign)):
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                rhs_node = item.value
                rhs = ast.unparse(rhs_node)[:260] if rhs_node is not None else ""
                for target in targets:
                    if isinstance(target, ast.Attribute):
                        facts["attr_assignments"].append((target.attr, rhs))
                    elif isinstance(target, ast.Name):
                        facts["name_assignments"].append((target.id, rhs))
                        if (isinstance(rhs_node, ast.Attribute)
                                and _dotted(rhs_node.value)):
                            saved_originals[target.id] = rhs_node.attr
                        if isinstance(rhs_node, ast.Call):
                            cls_hint = self._class_from_call(module, rhs_node)
                            if cls_hint:
                                var_types[target.id] = cls_hint
            if isinstance(item, ast.Call):
                dotted = _dotted(item.func)
                text = ast.unparse(item)[:700]
                facts["calls"].append((dotted, text))
                call_targets.append((dotted, item))
                # 假替身类调用
                if any(hint in dotted for hint in _FAKE_NAME_HINTS):
                    facts["mock_reasons"].add(f"fake-double: {dotted}")
            if isinstance(item, (ast.With, ast.AsyncWith)):
                for with_item in item.items:
                    if not isinstance(with_item.context_expr, ast.Call):
                        continue
                    cls_hint = self._class_from_call(module, with_item.context_expr)
                    if cls_hint:
                        if isinstance(with_item.optional_vars, ast.Name):
                            var_types[with_item.optional_vars.id] = cls_hint
                        for method in ("__enter__", "__exit__"):
                            target_cls = self._function_for(cls_hint[0], cls_hint[1], method)
                            if target_cls is not None:
                                call_targets.append((f"{cls_hint[1]}.{method}", with_item.context_expr))
                                callees.append(target_cls)
        for dotted, call in call_targets:
            for target in self._targets_for(module, func, dotted, call, var_types):
                if isinstance(target, _Function):
                    callees.append(target)

        # patch 事件：按名字识别 setattr/delattr/patch/setitem
        for dotted, call in call_targets:
            last = _last(dotted)
            if last not in ("setattr", "delattr", "patch", "setitem"):
                continue
            self._classify_patch(facts, call, dotted, saved_originals, nested_calls)

        # 生命周期槽注入（不通过 patch 也直接赋值）
        for attr, rhs in facts["attr_assignments"]:
            if attr == "_assistant" and "HarnessAssistant(" not in rhs:
                facts["mock_reasons"].add(f"inject-assistant: _assistant = {rhs[:120]}")
            elif attr in ("turn", "_turn") and "HarnessTurn(" not in rhs:
                facts["mock_reasons"].add(f"inject-turn: {attr} = {rhs[:120]}")
            elif attr in ("_client", "client", "_transport", "transport") and any(
                    tok in rhs for tok in ("Fake", "Stub", "Mock", "SimpleNamespace")):
                facts["mock_reasons"].add(f"inject-client: {attr} = {rhs[:120]}")


        self._direct_cache[func.key] = facts
        self._callees_cache[func.key] = callees
        return facts

    def _class_from_call(self, module: _Module, call: ast.Call):
        func = call.func
        if isinstance(func, ast.Name):
            if func.id in module.classes:
                return (module.name, func.id)
            alias = self._local_alias(module, func.id)
            if alias and alias[0] == "class":
                return (alias[1], alias[3])
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            alias = self._local_alias(module, func.value.id)
            if alias and alias[0] == "module":
                tmod = alias[1]
                if tmod.startswith("tests."):
                    tmod = tmod.split(".", 1)[1]
                target = self.modules.get(tmod)
                if target and func.attr in target.classes:
                    return (tmod, func.attr)
        return None

    def _targets_for(self, module: _Module, func: _Function, dotted: str, call: ast.Call,
                     var_types: dict[str, tuple[str, str]]) -> list[_Function]:
        targets: list[_Function] = []
        func_node = call.func
        if isinstance(func_node, ast.Name):
            alias = self._local_alias(module, func_node.id)
            if alias and alias[0] == "func":
                found = self._function_for(alias[1], alias[2], alias[3])
                if found:
                    targets.append(found)
        elif isinstance(func_node, ast.Attribute):
            attr = func_node.attr
            base = func_node.value
            if isinstance(base, ast.Name):
                bname = base.id
                if bname == "self" and func.cls:
                    found = self._function_for(func.module, func.cls, attr)
                    if found:
                        targets.append(found)
                elif bname in module.classes:
                    found = self._function_for(func.module, bname, attr)
                    if found:
                        targets.append(found)
                else:
                    alias = self._local_alias(module, bname)
                    if alias:
                        if alias[0] == "module":
                            tmod = alias[1]
                            if tmod.startswith("tests."):
                                tmod = tmod.split(".", 1)[1]
                            resolved = self._resolve_symbol(tmod, attr)
                            if resolved and resolved[0] == "func":
                                found = self._function_for(resolved[1], resolved[2], resolved[3])
                                if found:
                                    targets.append(found)
                        elif alias[0] == "class":
                            found = self._function_for(alias[1], alias[3], attr)
                            if found:
                                targets.append(found)
                    elif bname in var_types:
                        found = self._function_for(var_types[bname][0], var_types[bname][1], attr)
                        if found:
                            targets.append(found)
                # 同文件唯一方法名兜底（如上下文管理器返回的 world.start_turn）。
                candidates = self._methods.get((module.name, attr), [])
                if len(candidates) == 1:
                    found = self._function_for(candidates[0][0], candidates[0][1], candidates[0][2])
                    if found and found not in targets:
                        targets.append(found)
            elif isinstance(base, ast.Attribute):
                # self.client.submit / 链式属性：只按末级字段查同文件唯一方法名。
                candidates = self._methods.get((module.name, attr), [])
                if len(candidates) == 1:
                    found = self._function_for(candidates[0][0], candidates[0][1], candidates[0][2])
                    if found:
                        targets.append(found)
        return targets

    def _classify_patch(self, facts: dict, call: ast.Call, dotted: str,
                         saved_originals: dict[str, str],
                         nested_calls: dict[str, set[str]]) -> None:
        if len(call.args) < 2:
            return
        attr_node = call.args[1]
        attr_name = (attr_node.value if isinstance(attr_node, ast.Constant)
                     and isinstance(attr_node.value, str) else "")
        target_text = ast.unparse(call.args[0])
        text = ast.unparse(call)[:200]
        lifecycle = False
        if attr_name:
            if attr_name in _SYMBOL_TARGETS:
                lifecycle = True
            elif any(fragment in attr_name for fragment in _LIFECYCLE_FRAGMENTS):
                lifecycle = True
            elif attr_name in _GENERIC_IO and any(
                    tok in target_text.lower() for tok in _IO_TARGET_TOKENS):
                lifecycle = True
        else:
            # 位置参数是表达式（如变量）：按整段文本保守判
            if any(fragment in text for fragment in _LIFECYCLE_FRAGMENTS) and any(
                    tok in text for tok in ("Harness", "client", "Client", "transport",
                                            "Transport", "turn", "Turn", "lane", "Lane",
                                            "subprocess", "Popen", "SchedulerService")):
                lifecycle = True
        if not lifecycle:
            return
        # 观测包装：替换函数仍调用先保存的原方法（名称对应本次被 patch 的属性）。
        is_wrapper = False
        replacement = call.args[2] if len(call.args) >= 3 else None
        repl_name = None
        if isinstance(replacement, ast.Name):
            repl_name = replacement.id
        elif isinstance(replacement, ast.Lambda):
            repl_name = f"<lambda@{replacement.lineno}>"
        if repl_name:
            if isinstance(replacement, ast.Name) and repl_name in saved_originals:
                is_wrapper = True
            saved_names = {
                name for name, attr in saved_originals.items()
                if attr == attr_name or (attr_name and attr.endswith(attr_name))
            }
            calls = nested_calls.get(repl_name, set())
            if saved_names and any(
                    saved in calls or any(call_name.endswith("." + saved) for call_name in calls)
                    for saved in saved_names):
                is_wrapper = True
        if not is_wrapper:
            facts["mock_reasons"].add(f"monkeypatch-lifecycle: {text}")

    # ------------------------------------------------------------ 用例聚合
    def _resolve_fixture_param(self, module: _Module, name: str):
        module_fixtures = {n for n, node in module.funcs.items() if _is_fixture(node) or _is_autouse(node)}
        if name in module_fixtures:
            return _Function(module.name, None, module.funcs[name])
        if name in module.imports:
            kind = module.imports[name]
            if kind[0] == "symbol":
                resolved = self._resolve_import(kind[1], kind[2])
                if resolved and resolved[0] == "func":
                    target_module = self.modules.get(resolved[1].split(".")[-1])
                    if target_module:
                        node = target_module.funcs.get(resolved[3])
                        if node is not None and (_is_fixture(node) or _is_autouse(node)):
                            return _Function(target_module.name, None, node)
        return None

    def _case_facts(self, module: _Module, func: _Function,
                    fixtures: dict[str, tuple[_Function, str | None]]) -> dict:
        aggregate = {
            "calls": [], "attrs": set(), "strings": set(),
            "mock_reasons": set(), "spawn_kind": set(), "visited": 0,
        }
        queue: deque[tuple[_Function, int]] = deque([(func, 0)])
        seen: set[tuple[str, str | None, str]] = set()

        def add_function(target: _Function, depth: int) -> None:
            if target.key in seen or depth > 12:
                return
            seen.add(target.key)
            queue.append((target, depth))

        # 测试本体
        for argument in (*func.node.args.posonlyargs, *func.node.args.args,
                         *func.node.args.kwonlyargs):
            local = fixtures.get(argument.arg)
            if local:
                add_function(local[0], 0)
            else:
                imported = self._resolve_fixture_param(module, argument.arg)
                if imported:
                    add_function(imported, 0)
        # autouse 夹具
        for name, (fixture_func, _cls) in fixtures.items():
            if _is_autouse(fixture_func.node):
                add_function(fixture_func, 0)

        while queue:
            current, depth = queue.popleft()
            facts = self._analyze(current)
            aggregate["visited"] += 1
            aggregate["calls"].extend(facts["calls"])
            aggregate["attrs"].update(facts["attrs"])
            aggregate["strings"].update(facts["strings"])
            aggregate["mock_reasons"].update(facts["mock_reasons"])
            if depth < 12:
                for callee in self._callees_cache.get(current.key, ()):
                    add_function(callee, depth + 1)
        return aggregate

    def scan(self) -> dict[str, list[str]]:
        manifest: dict[str, list[str]] = {}
        for module_name, module in sorted(self.modules.items()):
            filename = f"{module_name}.py"
            if not module_name.startswith("test_") or filename in EXCLUDED_FILES:
                continue
            # 按模块统一算夹具，再按测试方法所在类补充类夹具
            base_fixtures: dict[str, tuple[_Function, str | None]] = {}
            for name, node in module.funcs.items():
                if _is_fixture(node) or _is_autouse(node):
                    base_fixtures[name] = (_Function(module.name, None, node), None)
            cases: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, str | None]] = []
            for name, node in module.funcs.items():
                if name.startswith("test_"):
                    cases.append((name, node, None))
            for cls_name, methods in module.class_methods.items():
                for name, node in methods.items():
                    if name.startswith("test_"):
                        cases.append((name, node, cls_name))
            names: list[str] = []
            for name, node, cls_name in cases:
                fixtures = dict(base_fixtures)
                if cls_name:
                    for mname, mnode in module.class_methods[cls_name].items():
                        if _is_fixture(mnode) or _is_autouse(mnode):
                            fixtures[mname] = (_Function(module.name, cls_name, mnode), cls_name)
                func = _Function(module.name, cls_name, node)
                aggregate = self._case_facts(module, func, fixtures)
                if self._is_true_e2e(aggregate):
                    names.append(name)
            if names:
                manifest[filename] = list(dict.fromkeys(names))
        return manifest

    def classify(self) -> list[dict]:
        """全部 `test_*` 用例的真 e2e 判定与原因，供报告/差额归类复算。"""
        rows: list[dict] = []
        for module_name, module in sorted(self.modules.items()):
            filename = f"{module_name}.py"
            if not module_name.startswith("test_") or filename in EXCLUDED_FILES:
                continue
            base_fixtures: dict[str, tuple[_Function, str | None]] = {}
            for name, node in module.funcs.items():
                if _is_fixture(node) or _is_autouse(node):
                    base_fixtures[name] = (_Function(module.name, None, node), None)
            cases: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, str | None]] = []
            for name, node in module.funcs.items():
                if name.startswith("test_") or name.startswith("Test"):
                    if name.startswith("test_"):
                        cases.append((name, node, None))
            for cls_name, methods in module.class_methods.items():
                for name, node in methods.items():
                    if name.startswith("test_"):
                        cases.append((name, node, cls_name))
            for name, node, cls_name in cases:
                fixtures = dict(base_fixtures)
                if cls_name:
                    for mname, mnode in module.class_methods[cls_name].items():
                        if _is_fixture(mnode) or _is_autouse(mnode):
                            fixtures[mname] = (_Function(module.name, cls_name, mnode), cls_name)
                func = _Function(module.name, cls_name, node)
                aggregate = self._case_facts(module, func, fixtures)
                verdict = self._evaluate(aggregate)
                rows.append({"file": filename, "case": name,
                             "true_e2e": verdict["true_e2e"], **verdict})
        return rows

    def _evaluate(self, aggregate: dict) -> dict:
        calls = aggregate["calls"]
        strings = aggregate["strings"]
        attrs = aggregate["attrs"]
        all_text = " ".join(text for _, text in calls)
        attr_last = set(attrs) | {_last(dotted) for dotted, _ in calls}
        mock_reasons = sorted(aggregate["mock_reasons"])

        # ---- 1. 真起进程 ----
        spawn: list[str] = []
        if any(_last(dotted) == "open_stdio" for dotted, _ in calls):
            spawn.append("open_stdio")
        has_supervisor = any(_last(dotted) == "HarnessSupervisor" for dotted, _ in calls)
        has_acquire = any(_last(dotted) == "acquire" for dotted, _ in calls)
        if has_supervisor and has_acquire:
            spawn.append("supervisor.acquire")
        for dotted, text in calls:
            last = _last(dotted)
            is_sub = ("subprocess." in dotted or last in ("Popen", "run_process")
                      or (last == "run" and "subprocess" in text))
            if is_sub and any(tok in text for tok in (
                    "pet-harness", "HARNESS_BINARY", "PET_HARNESS_BIN", "harness_binary",
                    "harness_copy", "python_for_child", "binary")):
                spawn.append("subprocess-harness")
                break
        engine_real = (
            any(attr in ("ENGINE_STDIO", "ENGINE_PIPE") for attr in attrs)
            or any("ENGINE_STDIO" in s or "ENGINE_PIPE" in s for s in strings)
            or any("assistant_harness_engine" in text and (
                    "ENGINE_STDIO" in text or "ENGINE_PIPE" in text
                    or '"stdio"' in text or '"pipe"' in text or "'stdio'" in text or "'pipe'" in text)
                   for _, text in calls)
            or any(("engine=" in text or "transport=" in text) and (
                    "ENGINE_STDIO" in text or "ENGINE_PIPE" in text
                    or '"stdio"' in text or '"pipe"' in text or "'stdio'" in text or "'pipe'" in text)
                   for _, text in calls)
        )
        env_override = False
        for dotted, text in calls:
            if _last(dotted) not in ("delenv", "setenv"):
                continue
            if not ("ENGINE_ENV" in text or "DSH_PET_ASSISTANT_ENGINE" in text
                    or "ENGINE_ENV" in attrs):
                continue
            if _last(dotted) == "delenv":
                env_override = True
            elif any(q in text for q in ('"off"', "'off'", '"OFF"', "'OFF'")):
                continue
            else:
                env_override = True
        wait_attrs = {"_pump", "_pump_until", "wait_for_qt", "wait_until", "waitUntil",
                      "_wait", "wait", "drain_until", "wait_for_terminal", "wait_children"}
        query_attrs = {"list_all_sessions", "fetch_range", "projection", "next_event",
                       "wait_for_terminal", "read_child", "diagnostics", "call",
                       "read_rewind", "restore_rewind", "submit"}
        has_wait_loop = any(attr in wait_attrs for attr in attr_last)
        if "processEvents" in attr_last and any(attr in query_attrs for attr in attr_last):
            has_wait_loop = True
        if "sleep" in attr_last and "processEvents" in attr_last:
            has_wait_loop = True
        if any(_last(d) == "get" and "timeout=" in text for d, text in calls):
            has_wait_loop = True
        has_wait = has_wait_loop
        has_panel_ctor = any(_last(d) == "AssistantPanel" for d, _ in calls)
        has_panel_send = "send_message" in attr_last
        if (has_panel_ctor and has_panel_send and has_wait_loop
                and (engine_real or env_override) and not mock_reasons):
            spawn.append("panel-real-engine")
        has_harness_assistant = any(_last(d) == "HarnessAssistant" for d, _ in calls)
        has_direct_submit = "submit_turn" in attr_last or "submit" in attr_last
        if has_harness_assistant and has_direct_submit and has_wait_loop and not mock_reasons:
            spawn.append("harness-assistant")

        # ---- 2. 真走调度 ----
        submit_like = any(attr in ("submit", "send_message", "submit_turn", "_submit")
                          for attr in attr_last)
        observe = has_wait or any(attr in {
            "next_event", "projection", "subscribe", "processEvents", "wait_gone",
            "drain_until", "wait_for",
        } for attr in attr_last) or any(tok in all_text for tok in (
            "turn_terminal", "next_event", "wait_for_terminal", "processEvents"))
        schedule_rpc = any(token in s for s in strings for token in (
            "schedule.create", "schedule.cancel", "schedule.list", "scheduleHost",
            "goal.submitWindow", "goal.create"))
        dispatch = bool(submit_like and (observe or "raises" in attr_last)) or (
            schedule_rpc and observe and any(attr in ("call", "submit") for attr in attr_last))
        scheduler_real = any("SchedulerService" in text for _, text in calls) and any(
            attr in ("start", "replan_now", "rearm") for attr in attr_last)

        broad_kinds = []
        all_names = set(attr_last) | {_last(d) for d, _ in calls}
        if has_panel_ctor:
            broad_kinds.append("panel")
        if any(name in all_names for name in ("HarnessClient", "HarnessClient.open_stdio", "Client", "open_stdio")):
            broad_kinds.append("harness_client")
        if has_harness_assistant:
            broad_kinds.append("harness_assistant")
        if has_supervisor:
            broad_kinds.append("harness_supervisor")
        if any(name in all_names for name in ("harness_binary", "serve_process", "child_env")):
            broad_kinds.append("harness_support")
        if any(name in all_names for name in ("isolated", "_real_panel", "_lane_panel",
                                              "_open_settings_panel")):
            broad_kinds.append("helper")
        if any(name in all_names for name in ("open_stdio",)):
            broad_kinds.append("open_stdio")
        true_e2e = bool(spawn) and dispatch and not mock_reasons
        if true_e2e:
            reason = "true-e2e"
        elif mock_reasons:
            reason = f"mock-lifecycle: {mock_reasons[0]}"
        elif not spawn:
            reason = "no-real-process"
        elif not dispatch:
            reason = "no-real-dispatch"
        else:
            reason = "other"
        return {
            "spawn_kind": sorted(set(spawn)),
            "dispatch": dispatch,
            "scheduler_real": scheduler_real,
            "mock_reasons": mock_reasons,
            "true_e2e": true_e2e,
            "reason": reason,
            "has_panel_send": has_panel_send,
            "has_wait": has_wait,
            "engine_real": engine_real,
            "env_override": env_override,
            "broad_kinds": sorted(set(broad_kinds)),
        }

    def _is_true_e2e(self, aggregate: dict) -> bool:
        return self._evaluate(aggregate)["true_e2e"]


def scan(tests_dir: Path | None = None) -> dict[str, list[str]]:
    return _Index(Path(tests_dir) if tests_dir else TESTS_DIR).scan()


def classify(tests_dir: Path | None = None) -> list[dict]:
    return _Index(Path(tests_dir) if tests_dir else TESTS_DIR).classify()


def load_baseline() -> dict[str, list[str]]:
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def write_baseline(manifest: dict[str, list[str]]) -> None:
    BASELINE_PATH.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def differences(current: dict[str, list[str]], baseline: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for name in sorted(set(current) - set(baseline)):
        out.append(f"+ 新文件（未登记）：{name}（{len(current[name])} 个用例）")
    for name in sorted(set(baseline) - set(current)):
        out.append(f"- 文件不再有真 e2e 用例：{name}")
    for name in sorted(set(current) & set(baseline)):
        added = [item for item in current[name] if item not in baseline[name]]
        removed = [item for item in baseline[name] if item not in current[name]]
        for item in added:
            out.append(f"+ {name}::{item}")
        for item in removed:
            out.append(f"- {name}::{item}")
    return out


def scale_sentence(manifest: dict[str, list[str]]) -> str:
    return f"{len(manifest)} 个文件 / {sum(len(names) for names in manifest.values())} 个用例"


def write_scale_sentence(manifest: dict[str, list[str]]) -> None:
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
    return out


def main(argv: list[str]) -> int:
    index = _Index(TESTS_DIR)
    current = index.scan()
    if "--update" in argv:
        previous = load_baseline() if BASELINE_PATH.is_file() else {}
        write_baseline(current)
        write_scale_sentence(current)
        remaining = problems(current)
        if remaining:
            print("自检未过，守卫仍会红：")
            print("\n".join(remaining))
            return 1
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
        print(f"真 e2e 基线已更新并自检通过：{scale_sentence(current)}")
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
