# -*- coding: utf-8 -*-
"""助手包与命名空间的静态守卫（S0）。

三条断言，都是"防未来的手滑"而不是"证明现在对"：

1. **`pet/assistant/**` 不许 import** `pet.chat.prompt` / `roleplay_state` /
   `thought_style` / `widgets` / `legacy_widgets` / `ai_settings_page`——
   前四个把角色人设与扮演状态绑进 system 拼装，后两个是聊天窗本体。
   助手要自己的一份拼装（设计稿 §2.3）。
2. **命名空间字面量只许出现在两个地方**：`pet/assistant/namespace.py`（助手侧唯一来源）
   与 `pet/catalog.py`（核心侧保留集，理由见 `test_assistant_namespace.py` 文件头）。
   其它核心模块不许再把 `"assistant"` 当角色名硬写。
   注意：**不能**全仓禁掉 `"assistant"` 这个字符串——它同时是聊天消息的 role
   （`ChatMessage("assistant", ...)`，全仓数十处），两者语义完全不同。
3. **`sessions` 根不许被全局枚举**：一旦有人把 `SessionStore(...).root` 下的每个
   子目录当角色列表，助手命名空间目录（`sessions[-inst]/assistant/`）就会以一个
   "叫 assistant 的角色"出现在界面上。按角色扫描（`root / character_id`）是允许的，
   被禁的是**直接枚举根**。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "pet"
ASSISTANT = PET / "assistant"

#: 助手包不许 import 的聊天模块（文件头已说明理由）。
FORBIDDEN_CHAT_MODULES = (
    "prompt",
    "roleplay_state",
    "thought_style",
    "widgets",
    "legacy_widgets",
    "ai_settings_page",
)

#: 允许出现命名空间字面量的文件：助手侧唯一来源（含**消息角色**常量）、核心侧保留集。
#: `ROLE_ASSISTANT` 是**消息角色**（`ChatMessage.role` 的取值），与存储命名空间
#: （`sessions/<character_id>/`）是两个概念——但两者都只许写一处，而 `cards.py`
#: 依赖 Qt（headless / 迁移这些 Qt-free 路径 import 不了），所以 2026-11-10 R2-Final
#: 起角色常量与命名空间常量同住 `namespace.py`，`cards.py` 从它取。载体因此从 4 个
#: 收窄到 3 个（`cards.py` 退出），见 `test_only_the_three_assistant_sources_carry_the_literal`。
NAMESPACE_LITERAL_FILES = (
    PET / "assistant" / "namespace.py",
    PET / "catalog.py",
)

#: 枚举"根"的方法名（配合"接收者是 *.root"判定）。
_ENUM_METHODS = frozenset({"iterdir", "glob", "listdir", "scandir"})

#: 承载"角色身份"的键名（字典键 / 关键字参数）。
_CHARACTER_ID_KEYS = frozenset({"character", "character_id"})


def _python_files(root: Path):
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _module_names(tree: ast.AST) -> set[str]:
    """收集一个模块 import 到的点号模块名（相对导入已还原成 pet.* 形态）。"""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            parts = [p for p in (node.module or "").split(".") if p]
            if node.level:
                parts = ["pet"] + parts  # 只需区分 pet.chat.* / pet.assistant.*，不求精确还原
            names.add(".".join(parts))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
    return names


def test_assistant_package_exists():
    assert (ASSISTANT / "__init__.py").is_file(), "S0 必须建立 pet/assistant 包"
    assert (ASSISTANT / "namespace.py").is_file()


@pytest.mark.parametrize("relative", sorted(
    p.relative_to(ROOT).as_posix() for p in _python_files(ASSISTANT)
))
def test_assistant_module_does_not_import_forbidden_chat_modules(relative):
    path = ROOT / relative
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules = _module_names(tree)
    hits = sorted(
        f"{module}.{name}"
        for module in modules
        for name in FORBIDDEN_CHAT_MODULES
        if module.endswith(f"chat.{name}") or module.endswith(f"chat/{name}")
    )
    assert not hits, f"{relative} 不得 import：{hits}"


def _character_context_literals(tree: ast.AST):
    """产出"在 character 位置硬写 `"assistant"`"的行号。

    只抓两类真实会出事的写法——**不能**全仓禁掉这个字符串：它同时是聊天消息的 role
    （`ChatMessage("assistant", ...)`、`{"role": "assistant"}`，全仓数十处），两者语义
    完全不同，全禁会把半个仓库判红。

    - 字典里 `"character"` / `"character_id"` 的值（审计行、任务 draft、rpc 参数）；
    - 关键字参数 `character=` / `character_id=`。
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (isinstance(key, ast.Constant) and key.value in _CHARACTER_ID_KEYS
                        and isinstance(value, ast.Constant) and value.value == "assistant"):
                    yield value.lineno
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if (keyword.arg in _CHARACTER_ID_KEYS
                        and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value == "assistant"):
                    yield keyword.value.lineno


#: 认作"功能模块 id 位置"的关键字名（值必须是模块 id，不是存储命名空间）。
_FEATURE_ID_KEYWORDS = frozenset({"feature_id"})


def _feature_gate_lines(tree: ast.AST) -> set[int]:
    """**功能模块 id 位置**的行号：`is_active("assistant")` 与 `feature_id="assistant"`。

    这两种位置上的 `"assistant"` 是 feature id：
    - `is_active(...)` 必须写**字面量**——`tests/test_feature_gate_guards.py::test_every_feature_has_a_gate_landing`
      按 AST 扫字面量认门控落点；
    - `feature_id=` 是同一语义的参数化形态（记忆提炼的模块闸）。

    它们与存储命名空间（`sessions/<character_id>/`）、消息角色（`ChatMessage.role`）
    是三个不同的概念，本守卫只管第一种不被误用。
    """
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = ""
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        if name == "is_active" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                lines.add(first.lineno)
        for keyword in node.keywords:
            if (keyword.arg in _FEATURE_ID_KEYWORDS
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)):
                lines.add(keyword.value.lineno)
    return lines


def test_namespace_literal_is_confined_to_the_two_sources():
    offenders: list[str] = []
    # (a) 助手包内：除 namespace.py / cards.py 外不许出现这个字面量（严格）
    for path in _python_files(ASSISTANT):
        if path in NAMESPACE_LITERAL_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        gate_lines = _feature_gate_lines(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value == "assistant":
                if node.lineno in gate_lines:
                    continue        # 功能模块 id 位置（见 _feature_gate_lines）
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    # (b) 全仓：不许把保留 id 硬写进 character 位置（字典值 / 关键字参数）
    for path in _python_files(PET):
        if path in NAMESPACE_LITERAL_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno in _character_context_literals(tree):
            offenders.append(f"{path.relative_to(ROOT).as_posix()}:{lineno}")
    assert not offenders, (
        "命名空间只许经常量引用：助手包内只有 pet/assistant/namespace.py 可以写字面量，"
        "核心侧只有 pet/catalog.py 的保留集；character 位置一律用常量。"
        f"越界位置：{offenders}")


def _receiver_text(node: ast.Call) -> str:
    try:
        return ast.unparse(node.func.value)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - 不可解析就当不命中
        return ""


def _first_arg_text(node: ast.Call) -> str:
    if not node.args:
        return ""
    try:
        return ast.unparse(node.args[0])
    except Exception:  # noqa: BLE001
        return ""


def _is_bare_star(node: ast.Call) -> bool:
    """`glob('*')` / `listdir('*')` 这类裸星号（枚举根）判定。"""
    if not node.args:
        return True
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value.strip() in {"*", "*.*", "*/"}
    return False


def _root_enumeration_lines(tree: ast.AST, *, file_hint: str = "") -> list[int]:
    """找出"把某个 store 的 root 当角色清单来枚举"的调用行号。

    覆盖两种写法：`<x>.root.iterdir()` / `os.scandir(<x>.root)`。
    判定只看"这个 root 属于谁"：
    - 接收者名字里带 `store` / `session`（`store.root`、`self.store.root`、
      `SessionStore(cfg).root`）→ 算 sessions 根；
    - 接收者是裸 `self.root` / `cls.root` 时看**文件**：只有 sessions 相关文件里的
      裸 `self.root` 才算（`pet/agent_exec/audit.py` 的 `PhaseStore.root` 是
      `exec-inflight/` 目录，与角色无关，不能误伤）；
    - `self.root / character_id` 与 `self.root.glob(f'*/{sid}.json')` 这类**按角色/按 id
      定位**的写法不算——它们不是"把所有目录当角色"。
    """
    hint = str(file_hint or "").lower()
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            name = func.attr
            receiver = _receiver_text(node)
            if receiver.endswith(".root"):
                hits_root = True
                rest = node                      # 参数原样参与"裸星号"判定
            elif name in {"scandir", "listdir", "walk"}:
                # os.scandir(<x>.root) 形态：真正的目标是第一个实参
                receiver = _first_arg_text(node)
                hits_root = receiver.endswith(".root")
                rest = ast.Call(func=func, args=node.args[1:], keywords=node.keywords)
            else:
                continue
        elif isinstance(func, ast.Name) and func.id in _ENUM_METHODS:
            name = func.id
            receiver = _first_arg_text(node)
            hits_root = receiver.endswith(".root")
            rest = ast.Call(func=func, args=node.args[1:], keywords=node.keywords)
        else:
            continue
        if not hits_root:
            continue
        lowered = receiver.lower()
        belongs_to_sessions = (
            "store" in lowered
            or "session" in lowered
            or (lowered in {"self.root", "cls.root"} and "session" in hint)
        )
        if not belongs_to_sessions:
            continue
        if name in {"iterdir", "scandir", "walk"} or _is_bare_star(rest):
            lines.append(node.lineno)
    return lines


def test_root_enumeration_guard_catches_the_dangerous_idioms():
    """守卫自证：它必须真的抓到坏写法，且不误伤按角色定位/别的 store 的既有写法。"""
    bad = (
        "store.root.iterdir()",
        "os.scandir(store.root)",
        "store.root.glob('*')",
        "os.listdir(store.root)",
        "SessionStore(cfg).root.iterdir()",
    )
    for source in bad:
        assert _root_enumeration_lines(ast.parse(source)), source

    # 裸 self.root 只在 sessions 相关文件里算（PhaseStore 的 root 是 exec-inflight/）
    assert _root_enumeration_lines(
        ast.parse("self.root.iterdir()"), file_hint="pet/chat/session_store.py")
    assert not _root_enumeration_lines(
        ast.parse("self.root.iterdir()"), file_hint="pet/agent_exec/audit.py")

    good = (
        "store.root / character_id",
        "store.root.glob(f'*/{session_id}.json')",
        "os.scandir(folder)",
        "characters_root.iterdir()",
        "os.listdir(self.root)",
    )
    for source in good:
        assert not _root_enumeration_lines(ast.parse(source), file_hint="pet/agent_exec/audit.py"), source


def test_sessions_root_is_not_enumerated_globally():
    """不许把 sessions 根下的每个子目录当角色（会把 assistant 目录当成角色）。"""
    offenders: list[str] = []
    for path in _python_files(PET):
        relative = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno in _root_enumeration_lines(tree, file_hint=relative):
            offenders.append(f"{relative}:{lineno}")
    assert not offenders, (
        "不许对 sessions 根做全局枚举（会把 assistant 目录当成角色）。"
        f"越界位置：{offenders}")


def test_builtin_assets_have_no_reserved_character_dir():
    assert not (ROOT / "assets" / "characters" / "assistant").exists()
    assert (ROOT / "assets" / "characters" / "shenshen").is_dir()


def test_only_the_three_assistant_sources_carry_the_literal():
    """守卫自证：助手包内写这个字面量的文件必须恰好是三个，各有各的理由。

    - `namespace.py`：存储命名空间 + 消息角色常量（**唯一来源**，Qt-free）
    - `entry.py`：功能模块 id（`is_active("assistant")`，门控守卫要求字面量）
    - `panel.py`：功能模块 id（`feature_id="assistant"`，记忆提炼的模块闸）

    `cards.py` 在 2026-11-10 R2-Final 退出这一组：它的 `ROLE_*` 改成从 `namespace.py`
    取（`cards` 依赖 Qt，而 Qt-free 的装配/迁移模块必须也能拿到同一对常量）。
    多一处意味着有人绕过了常量（例如在新模块里手写 `"assistant"` 当地址用）。
    """
    carriers = []
    for path in _python_files(ASSISTANT):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        gate_lines = _feature_gate_lines(tree)
        has = any(
            isinstance(node, ast.Constant) and node.value == "assistant"
            and node.lineno not in gate_lines
            for node in ast.walk(tree)
        ) or any(node.lineno in gate_lines for node in ast.walk(tree)
                 if isinstance(node, ast.Constant))
        if has:
            carriers.append(path.relative_to(PET).as_posix())
    carriers.sort()
    assert carriers == ["assistant/entry.py", "assistant/namespace.py",
                        "assistant/panel.py"], carriers


def test_assistant_brand_is_a_type_imprint_not_a_raster_logo():
    """品牌是**字体印记**，不是位图 logo：助手包里不许再出现鲸蛙素材或取图入口。

    用户明确不要鲸蛙 logo（视觉第二版）。这条守卫盯的是"以后有人又把它加回来"：
    包内任何模块都不许引用 `jingwa` 素材名，也不许再有 `brand_pixmap` /
    `circular_pixmap` 这类位图品牌入口。
    """
    banned = ("jingwa", "brand_pixmap", "circular_pixmap")
    offenders = {}
    for path in _python_files(ASSISTANT):
        text = path.read_text(encoding="utf-8").lower()
        hits = [token for token in banned if token in text]
        if hits:
            offenders[path.relative_to(PET).as_posix()] = hits
    assert not offenders, f"助手包里还有位图品牌入口：{offenders}"

    styles = ASSISTANT / "assistant_styles.qss"
    assert "image:" not in styles.read_text(encoding="utf-8"), "QSS 里不该引用图片"
